"""5-minute bar fill/exit simulation for the paper ledger.

Fill modes:
  - touch: bar extreme reaches the limit (legacy / optimistic)
  - trade_through: price must trade strictly through the limit (stricter; scoreboard default)

Rule sets:
  - legacy: historical behavior. A 5m bar that trades through the limit and
    touches the target is booked as ``exit_target_same_bar_as_fill``. No entry
    window, no slippage, caller-supplied fees. Kept so old fills can be resimulated.
  - honest (default): paper results Bob can compare to a Robinhood cash account.
    See ``HONEST_FILL_POLICY``.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from investment_agent.finance import regulatory_sell_fee
from investment_agent.opening_drive import OPENING_DRIVE_END, OPENING_DRIVE_START
from investment_agent.pullback_entry import LIMIT_FILL_DEADLINE, LIMIT_FILL_DEADLINE_LABEL
from investment_agent.strategy import ENTRY_WINDOW_ET

ET = ZoneInfo("America/New_York")
FLATTEN_BEFORE = time(15, 55)

FillMode = Literal["touch", "trade_through"]
FILL_MODE_TOUCH = "touch"
FILL_MODE_TRADE_THROUGH = "trade_through"
VALID_FILL_MODES = frozenset({FILL_MODE_TOUCH, FILL_MODE_TRADE_THROUGH})

RULES_LEGACY = "legacy"
RULES_HONEST = "honest"
VALID_RULES = frozenset({RULES_LEGACY, RULES_HONEST})

ENTRY_TYPE_STANDARD = "standard"
ENTRY_TYPE_OPENING_DRIVE = "opening_drive"
VALID_ENTRY_TYPES = frozenset({ENTRY_TYPE_STANDARD, ENTRY_TYPE_OPENING_DRIVE})

# Adverse slippage per side. The modeled band is 1–2 bps; 1.5 is the midpoint.
# Prices are then rounded adversely to the next cent (buys up, sells down).
SLIPPAGE_BPS_PER_SIDE = 1.5

HONEST_FILL_POLICY = (
    "Standard entries fill only inside ENTRY_WINDOW_ET (10:00–14:30 ET) and "
    "still cancel at the 12:30 ET limit deadline. Opening Drive is a separate "
    "entry type and may fill only from 9:35 until 9:46 ET. "
    "A limit buy fills only when the bar opens strictly above the limit and "
    "then reaches it. A bar that opens at or below the limit is not a fill "
    "(falling knife / gap-through), including a 10:00 ET bar that is already "
    "through the buy and the stop. A later bar that opens back above the limit "
    "and pulls back through it before the deadline can still fill. "
    "When the fill's 5-minute bar also touches the target, the print order is "
    "unknowable: use 1-minute bars if they were supplied; otherwise a stop touch "
    "(alone or with the target) is stop-first, and a target-only touch is not a "
    "win — the exit waits for a later bar, or the session close if none comes. "
    "A stop that gaps through fills at that bar's open. "
    "Each side pays 1.5 bps adverse slippage. Sells pay Robinhood regulatory "
    "fees (SEC, FINRA TAF from 2027-01-01, CAT); buys pay no commission."
)


def resolve_fill_mode(explicit: str | None = None) -> FillMode:
    raw = (explicit or os.getenv("PAPER_FILL_MODE", FILL_MODE_TRADE_THROUGH)).strip().lower()
    if raw not in VALID_FILL_MODES:
        return FILL_MODE_TRADE_THROUGH  # type: ignore[return-value]
    return raw  # type: ignore[return-value]


def resolve_rules(explicit: str | None = None) -> str:
    raw = (explicit or os.getenv("PAPER_SIM_RULES", RULES_HONEST)).strip().lower()
    if raw not in VALID_RULES:
        return RULES_HONEST
    return raw


def entry_window_bounds(label: str = ENTRY_WINDOW_ET) -> tuple[time, time]:
    """Parse ``ENTRY_WINDOW_ET`` (``10:00–14:30``) into start and end times."""
    cleaned = label.replace("–", "-").replace("—", "-").replace(" ", "")
    start_s, end_s = cleaned.split("-", 1)
    sh, sm = start_s.split(":")
    eh, em = end_s.split(":")
    return time(int(sh), int(sm)), time(int(eh), int(em))


def _bar_time_et(bar: dict) -> datetime | None:
    ts = bar.get("ts")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def _opens_above_limit(bar: dict, limit_px: float) -> bool:
    """True when this bar's open is strictly above the resting limit."""
    return float(bar["open"]) > float(limit_px)


def _price_reaches_limit(bar: dict, buy: float, mode: FillMode) -> bool:
    """Touch: low at or through the limit. Trade-through: low strictly through."""
    low = float(bar["low"])
    if mode == FILL_MODE_TRADE_THROUGH:
        return low < buy
    return low <= buy


def _entry_hit(
    bar: dict,
    buy: float,
    mode: FillMode,
    *,
    require_from_above: bool = True,
) -> bool:
    """Limit pullback: the bar must open above the limit, then reach it.

    A bar that opens at or below the buy has already gapped through the
    resting limit. Filling it buys a falling knife (and, when that open is
    also through the stop, the honest sim gap-stops far past the planned
    risk). Touch and trade-through both use this guard. A later bar that
    opens back above the limit and pulls back through it can still fill.

    ``require_from_above=False`` is the pre-honesty touch used by the legacy
    walk so old fills can be resimulated. Honest entries, including the
    1-minute walk, keep the default.
    """
    if require_from_above and not _opens_above_limit(bar, buy):
        return False
    return _price_reaches_limit(bar, buy, mode)


_OPEN_THROUGH_NOTE = "skipped a bar that opened at or below the limit"


def _with_open_through_note(detail: str, opened_through: bool) -> str:
    if not opened_through:
        return detail
    return f"{detail}; {_OPEN_THROUGH_NOTE}"


def _stop_hit(bar: dict, stop: float, mode: FillMode) -> bool:
    low = float(bar["low"])
    if mode == FILL_MODE_TRADE_THROUGH:
        return low < stop
    return low <= stop


def _target_hit(bar: dict, target: float, mode: FillMode) -> bool:
    high = float(bar["high"])
    if mode == FILL_MODE_TRADE_THROUGH:
        return high > target
    return high >= target


def _gaps_through_stop(bar: dict, stop: float, mode: FillMode) -> bool:
    """True when the bar opens through the stop (fill the stop at the open)."""
    opened = float(bar["open"])
    if mode == FILL_MODE_TRADE_THROUGH:
        return opened < stop
    return opened <= stop


def _adverse_price(price: float, side: str, bps: float) -> float:
    """Slip ``bps`` against the fill, then round to the worse cent."""
    raw = float(price)
    if bps > 0:
        adj = raw * (bps / 10_000.0)
        raw = raw + adj if side == "buy" else raw - adj
    cents = raw * 100.0
    if side == "buy":
        return math.ceil(cents - 1e-9) / 100.0
    return math.floor(cents + 1e-9) / 100.0


def _bar_exit_price(
    *,
    target: float,
    stop: float,
    bar: dict,
    mode: FillMode,
) -> tuple[float | None, str | None]:
    """Legacy intrabar exit. Both extremes → stop (already conservative)."""
    if _stop_hit(bar, stop, mode) and _target_hit(bar, target, mode):
        return stop, "stop"
    if _stop_hit(bar, stop, mode):
        return stop, "stop"
    if _target_hit(bar, target, mode):
        return target, "target"
    return None, None


def _eligible_entry_bar(when: datetime, entry_type: str) -> bool:
    clock = when.time()
    if entry_type == ENTRY_TYPE_OPENING_DRIVE:
        return OPENING_DRIVE_START <= clock < OPENING_DRIVE_END
    start, end = entry_window_bounds()
    if clock < start or clock > end:
        return False
    return clock <= LIMIT_FILL_DEADLINE


def _entry_closed(when: datetime, entry_type: str) -> bool:
    clock = when.time()
    if entry_type == ENTRY_TYPE_OPENING_DRIVE:
        return clock >= OPENING_DRIVE_END
    return clock > LIMIT_FILL_DEADLINE


def _window_label(entry_type: str) -> str:
    if entry_type == ENTRY_TYPE_OPENING_DRIVE:
        return (
            f"Opening Drive {OPENING_DRIVE_START.strftime('%H:%M')}–"
            f"{OPENING_DRIVE_END.strftime('%H:%M')} ET"
        )
    start, end = entry_window_bounds()
    return (
        f"standard window {start.strftime('%H:%M')}–{end.strftime('%H:%M')} ET "
        f"(limit deadline {LIMIT_FILL_DEADLINE_LABEL})"
    )


def _minute_slice(minute_bars: list[dict] | None, bar_start: datetime) -> list[dict]:
    if not minute_bars:
        return []
    end = bar_start + timedelta(minutes=5)
    chosen: list[tuple[datetime, dict]] = []
    for bar in minute_bars:
        stamp = _bar_time_et(bar)
        if stamp is None:
            continue
        if bar_start <= stamp < end:
            chosen.append((stamp, bar))
    chosen.sort(key=lambda item: item[0])
    return [bar for _, bar in chosen]


def _walk_minutes(
    minutes: list[dict],
    *,
    buy: float,
    target: float,
    stop: float,
    mode: FillMode,
) -> dict[str, Any]:
    """Resolve a 5m fill bar from 1-minute prints. Same-minute target is not a win."""
    in_position = False
    deferred_target = False
    for bar in minutes:
        gap = _gaps_through_stop(bar, stop, mode)
        if not in_position:
            if not _entry_hit(bar, buy, mode):
                continue
            in_position = True
            if gap or _stop_hit(bar, stop, mode):
                return {
                    "action": "exit",
                    "price": float(bar["open"]) if gap else stop,
                    "reason": "stop",
                    "gap": gap,
                    "resolution": "minute_bars_stop_first",
                }
            if _target_hit(bar, target, mode):
                deferred_target = True
            continue
        if gap:
            return {
                "action": "exit",
                "price": float(bar["open"]),
                "reason": "stop",
                "gap": True,
                "resolution": "minute_bars",
            }
        hit_stop = _stop_hit(bar, stop, mode)
        hit_target = _target_hit(bar, target, mode)
        if hit_stop:
            return {
                "action": "exit",
                "price": stop,
                "reason": "stop",
                "gap": False,
                "resolution": "minute_bars_stop_first" if hit_target else "minute_bars",
            }
        if hit_target:
            return {
                "action": "exit",
                "price": target,
                "reason": "target",
                "gap": False,
                "resolution": "minute_bars",
            }
    if not in_position:
        return {"action": "no_entry"}
    if deferred_target:
        return {"action": "defer", "resolution": "minute_same_bar_target_deferred"}
    return {"action": "hold", "resolution": "minute_bars"}


def _fill_bar_decision(
    bar: dict,
    *,
    buy: float,
    target: float,
    stop: float,
    mode: FillMode,
    minute_bars: list[dict] | None,
) -> dict[str, Any]:
    stamp = _bar_time_et(bar)
    if stamp is not None:
        minutes = _minute_slice(minute_bars, stamp)
        if minutes:
            walked = _walk_minutes(minutes, buy=buy, target=target, stop=stop, mode=mode)
            if walked["action"] != "no_entry":
                return walked
    gap = _gaps_through_stop(bar, stop, mode)
    hit_stop = _stop_hit(bar, stop, mode)
    hit_target = _target_hit(bar, target, mode)
    if gap or hit_stop:
        return {
            "action": "exit",
            "price": float(bar["open"]) if gap else stop,
            "reason": "stop",
            "gap": gap,
            "resolution": "stop_first_no_minute_bars",
        }
    if hit_target:
        return {"action": "defer", "resolution": "same_bar_target_deferred"}
    return {"action": "hold", "resolution": "fill_bar_open"}


def _later_bar_decision(
    bar: dict,
    *,
    target: float,
    stop: float,
    mode: FillMode,
) -> dict[str, Any]:
    gap = _gaps_through_stop(bar, stop, mode)
    if gap:
        return {
            "action": "exit",
            "price": float(bar["open"]),
            "reason": "stop",
            "gap": True,
            "resolution": "gap_through_stop",
        }
    hit_stop = _stop_hit(bar, stop, mode)
    hit_target = _target_hit(bar, target, mode)
    if hit_stop:
        return {
            "action": "exit",
            "price": stop,
            "reason": "stop",
            "gap": False,
            "resolution": "stop_first" if hit_target else "stop",
        }
    if hit_target:
        return {
            "action": "exit",
            "price": target,
            "reason": "target",
            "gap": False,
            "resolution": "later_bar",
        }
    return {"action": "hold", "resolution": "later_bar"}


def _priced_exit(
    *,
    base: dict[str, Any],
    buy: float,
    exit_raw: float,
    shares: int,
    buy_fee: float,
    sell_fee: float,
    session_date: str | None,
    slippage_bps: float,
    fee_model: str,
    reason: str,
    gap: bool,
    resolution: str | None,
    same_bar: bool,
) -> dict[str, Any]:
    entry_px = _adverse_price(buy, "buy", slippage_bps)
    exit_px = _adverse_price(exit_raw, "sell", slippage_bps)
    fee_buy = float(buy_fee)
    fee_sell = float(sell_fee)
    if fee_model == "robinhood":
        fee_buy = 0.0
        fee_sell = regulatory_sell_fee(
            shares,
            shares * exit_px,
            session_date=session_date,
        )
    net = round(shares * (exit_px - entry_px) - fee_buy - fee_sell, 2)
    scenario = f"exit_{reason}_same_bar_as_fill" if same_bar else f"exit_{reason}"
    detail_bits = [base.get("detail") or ""]
    if resolution:
        detail_bits.append(resolution.replace("_", " "))
    if gap:
        detail_bits.append(f"stop gapped through, filled at bar open {exit_raw:.2f}")
    if slippage_bps:
        detail_bits.append(f"slippage {slippage_bps:.1f} bps/side")
    return {
        **base,
        "scenario": scenario,
        "filled": True,
        "complete": True,
        "exit_price": exit_px,
        "exit_price_raw": exit_raw,
        "exit_reason": reason,
        "entry_price": entry_px,
        "entry_price_raw": buy,
        "net_pnl": net,
        "buy_fee": fee_buy,
        "sell_fee": fee_sell,
        "slippage_bps": slippage_bps,
        "gap_stop": gap,
        "same_bar_resolution": resolution,
        "detail": "; ".join(bit for bit in detail_bits if bit),
    }


def simulate_round_trip_5m(
    day_bars: list[dict],
    *,
    buy: float,
    sell: float,
    stop: float,
    shares: int,
    buy_fee: float,
    sell_fee: float,
    as_of_et: datetime | None = None,
    fill_mode: str | None = None,
    rules: str | None = None,
    entry_type: str = ENTRY_TYPE_STANDARD,
    minute_bars: list[dict] | None = None,
    session_date: str | None = None,
    slippage_bps: float | None = None,
    fee_model: str | None = None,
) -> dict[str, Any]:
    """Walk 5m bars for a limit fill, then target / stop / EOD.

    ``rules="legacy"`` reproduces the pre-honesty simulator (same-bar target
    counted as a win). ``rules="honest"`` is the default; see ``HONEST_FILL_POLICY``.
    """
    rule = resolve_rules(rules)
    if rule == RULES_LEGACY:
        legacy = _simulate_legacy_round_trip(
            day_bars,
            buy=buy,
            sell=sell,
            stop=stop,
            shares=shares,
            buy_fee=buy_fee,
            sell_fee=sell_fee,
            as_of_et=as_of_et,
            fill_mode=fill_mode,
        )
        legacy["rules"] = RULES_LEGACY
        legacy["entry_type"] = entry_type
        legacy["buy_fee"] = float(buy_fee)
        legacy["sell_fee"] = float(sell_fee)
        legacy["slippage_bps"] = 0.0
        return legacy
    return _simulate_honest_round_trip(
        day_bars,
        buy=buy,
        sell=sell,
        stop=stop,
        shares=shares,
        buy_fee=buy_fee,
        sell_fee=sell_fee,
        as_of_et=as_of_et,
        fill_mode=fill_mode,
        entry_type=entry_type if entry_type in VALID_ENTRY_TYPES else ENTRY_TYPE_STANDARD,
        minute_bars=minute_bars,
        session_date=session_date,
        slippage_bps=SLIPPAGE_BPS_PER_SIDE if slippage_bps is None else float(slippage_bps),
        fee_model=fee_model or "robinhood",
    )


def _simulate_legacy_round_trip(
    day_bars: list[dict],
    *,
    buy: float,
    sell: float,
    stop: float,
    shares: int,
    buy_fee: float,
    sell_fee: float,
    as_of_et: datetime | None = None,
    fill_mode: str | None = None,
) -> dict[str, Any]:
    """Pre-honesty walk. Do not add the entry window, slippage, or fee model here.

    Fills use ``_entry_hit(..., require_from_above=False)`` so a bar that
    already opened through the limit still counts, matching old bookings.
    """
    mode = resolve_fill_mode(fill_mode)
    if not day_bars:
        if as_of_et is not None:
            when = as_of_et
            if when.tzinfo is None:
                when = when.replace(tzinfo=ET)
            else:
                when = when.astimezone(ET)
            if when.timetz().replace(tzinfo=None) <= LIMIT_FILL_DEADLINE:
                return {
                    "scenario": "waiting_for_bars",
                    "filled": False,
                    "net_pnl": None,
                    "complete": False,
                    "fill_mode": mode,
                    "detail": (
                        "No 5m bars yet — waiting until "
                        f"{LIMIT_FILL_DEADLINE_LABEL} (or until bars arrive)"
                    ),
                }
        return {
            "scenario": "no_5m_bars",
            "filled": False,
            "net_pnl": None,
            "complete": True,
            "fill_mode": mode,
            "detail": "No 5m bars for this ticker/date",
        }

    bars = day_bars
    if as_of_et is not None:
        bars = []
        for bar in day_bars:
            t = _bar_time_et(bar)
            if t is not None and t <= as_of_et:
                bars.append(bar)
        if not bars:
            return {
                "scenario": "waiting_for_bars",
                "filled": False,
                "net_pnl": None,
                "complete": False,
                "fill_mode": mode,
                "detail": "No 5m bars yet today",
            }

    fill_bar = None
    fill_ts = None
    for bar in bars:
        t = _bar_time_et(bar)
        if t is None:
            continue
        if t.time() > LIMIT_FILL_DEADLINE:
            break
        if _entry_hit(bar, buy, mode, require_from_above=False):
            fill_bar = bar
            fill_ts = t.isoformat()
            break

    verb = "traded through" if mode == FILL_MODE_TRADE_THROUGH else "touched"
    if fill_bar is None:
        last_t = _bar_time_et(bars[-1]) if bars else None
        if as_of_et is not None and (
            last_t is None or last_t.time() <= LIMIT_FILL_DEADLINE
        ):
            return {
                "scenario": "waiting_for_fill",
                "filled": False,
                "net_pnl": None,
                "complete": False,
                "fill_mode": mode,
                "detail": (
                    f"Limit ${buy:.2f} not {verb} yet "
                    f"(deadline {LIMIT_FILL_DEADLINE_LABEL})"
                ),
            }
        return {
            "scenario": "no_fill_by_1130",
            "filled": False,
            "net_pnl": 0.0,
            "complete": True,
            "fill_mode": mode,
            "detail": (
                f"Limit ${buy:.2f} not {verb} by {LIMIT_FILL_DEADLINE_LABEL} ({mode})"
            ),
        }

    started = False
    for bar in bars:
        t = _bar_time_et(bar)
        if t is None:
            continue
        if not started:
            if bar is fill_bar or (fill_ts and t.isoformat() == fill_ts):
                started = True
            else:
                continue
            exit_px, reason = _bar_exit_price(target=sell, stop=stop, bar=bar, mode=mode)
            if exit_px is not None and reason is not None:
                net = round(shares * (exit_px - buy) - buy_fee - sell_fee, 2)
                return {
                    "scenario": f"exit_{reason}_same_bar_as_fill",
                    "filled": True,
                    "complete": True,
                    "fill_mode": mode,
                    "fill_ts": fill_ts,
                    "exit_ts": t.isoformat(),
                    "exit_price": exit_px,
                    "exit_reason": reason,
                    "entry_price": buy,
                    "net_pnl": net,
                    "detail": f"Filled ({mode}) then {reason} on same 5m bar",
                }
            continue

        exit_px, reason = _bar_exit_price(target=sell, stop=stop, bar=bar, mode=mode)
        if exit_px is not None and reason is not None:
            net = round(shares * (exit_px - buy) - buy_fee - sell_fee, 2)
            return {
                "scenario": f"exit_{reason}",
                "filled": True,
                "complete": True,
                "fill_mode": mode,
                "fill_ts": fill_ts,
                "exit_ts": t.isoformat(),
                "exit_price": exit_px,
                "exit_reason": reason,
                "entry_price": buy,
                "net_pnl": net,
                "detail": f"Filled {fill_ts} ({mode}); exited {reason} @ {exit_px:.2f}",
            }

    if as_of_et is not None:
        last = bars[-1]
        last_t = _bar_time_et(last)
        if last_t is None or last_t.time() < datetime.strptime("16:00", "%H:%M").time():
            return {
                "scenario": "open_waiting_exit",
                "filled": True,
                "complete": False,
                "fill_mode": mode,
                "fill_ts": fill_ts,
                "entry_price": buy,
                "exit_price": None,
                "exit_reason": None,
                "net_pnl": None,
                "detail": "Filled; waiting for target/stop/EOD",
            }

    last = bars[-1]
    last_t = _bar_time_et(last)
    close_px = float(last["close"])
    net = round(shares * (close_px - buy) - buy_fee - sell_fee, 2)
    return {
        "scenario": "exit_eod_close",
        "filled": True,
        "complete": True,
        "fill_mode": mode,
        "fill_ts": fill_ts,
        "exit_ts": last_t.isoformat() if last_t else None,
        "exit_price": close_px,
        "exit_reason": "eod_close",
        "entry_price": buy,
        "net_pnl": net,
        "detail": f"Filled ({mode}); EOD close exit",
    }


def _simulate_honest_round_trip(
    day_bars: list[dict],
    *,
    buy: float,
    sell: float,
    stop: float,
    shares: int,
    buy_fee: float,
    sell_fee: float,
    as_of_et: datetime | None,
    fill_mode: str | None,
    entry_type: str,
    minute_bars: list[dict] | None,
    session_date: str | None,
    slippage_bps: float,
    fee_model: str,
) -> dict[str, Any]:
    mode = resolve_fill_mode(fill_mode)
    label = _window_label(entry_type)
    opened_through = False

    def _tag(row: dict[str, Any]) -> dict[str, Any]:
        row["rules"] = RULES_HONEST
        row["entry_type"] = entry_type
        row["slippage_bps"] = slippage_bps
        row["skipped_falling_knife"] = opened_through
        return row

    if not day_bars:
        if as_of_et is not None:
            when = as_of_et
            if when.tzinfo is None:
                when = when.replace(tzinfo=ET)
            else:
                when = when.astimezone(ET)
            if not _entry_closed(when, entry_type):
                return _tag(
                    {
                        "scenario": "waiting_for_bars",
                        "filled": False,
                        "net_pnl": None,
                        "complete": False,
                        "fill_mode": mode,
                        "detail": (
                            f"No 5m bars yet — waiting for {label}"
                        ),
                    }
                )
        return _tag(
            {
                "scenario": "no_5m_bars",
                "filled": False,
                "net_pnl": None,
                "complete": True,
                "fill_mode": mode,
                "detail": "No 5m bars for this ticker/date",
            }
        )

    bars = day_bars
    if as_of_et is not None:
        when = as_of_et if as_of_et.tzinfo is not None else as_of_et.replace(tzinfo=ET)
        when = when.astimezone(ET)
        bars = []
        for bar in day_bars:
            t = _bar_time_et(bar)
            if t is not None and t <= when:
                bars.append(bar)
        if not bars:
            return _tag(
                {
                    "scenario": "waiting_for_bars",
                    "filled": False,
                    "net_pnl": None,
                    "complete": False,
                    "fill_mode": mode,
                    "detail": "No 5m bars yet today",
                }
            )
    else:
        when = None

    fill_bar = None
    fill_ts = None
    for bar in bars:
        t = _bar_time_et(bar)
        if t is None:
            continue
        if _entry_closed(t, entry_type):
            break
        if not _eligible_entry_bar(t, entry_type):
            continue
        if _entry_hit(bar, buy, mode):
            fill_bar = bar
            fill_ts = t.isoformat()
            break
        if _price_reaches_limit(bar, buy, mode) and not _opens_above_limit(bar, buy):
            opened_through = True

    verb = "traded through" if mode == FILL_MODE_TRADE_THROUGH else "touched"
    if fill_bar is None:
        last_t = _bar_time_et(bars[-1]) if bars else None
        still_open = when is not None and not _entry_closed(when, entry_type)
        if still_open and (last_t is None or not _entry_closed(last_t, entry_type)):
            return _tag(
                {
                    "scenario": "waiting_for_fill",
                    "filled": False,
                    "net_pnl": None,
                    "complete": False,
                    "fill_mode": mode,
                    "detail": _with_open_through_note(
                        f"Limit ${buy:.2f} not {verb} yet ({label})",
                        opened_through,
                    ),
                }
            )
        scenario = (
            "no_fill_opening_drive"
            if entry_type == ENTRY_TYPE_OPENING_DRIVE
            else "no_fill_by_1130"
        )
        return _tag(
            {
                "scenario": scenario,
                "filled": False,
                "net_pnl": 0.0,
                "complete": True,
                "fill_mode": mode,
                "detail": _with_open_through_note(
                    f"Limit ${buy:.2f} not {verb} during {label} ({mode})",
                    opened_through,
                ),
            }
        )

    def _finish(decision: dict[str, Any], bar: dict, *, same_bar: bool) -> dict[str, Any]:
        stamp = _bar_time_et(bar)
        base = {
            "fill_mode": mode,
            "fill_ts": fill_ts,
            "exit_ts": stamp.isoformat() if stamp else None,
            "detail": f"Filled ({mode}) during {_window_label(entry_type)}",
        }
        return _tag(
            _priced_exit(
                base=base,
                buy=buy,
                exit_raw=float(decision["price"]),
                shares=shares,
                buy_fee=buy_fee,
                sell_fee=sell_fee,
                session_date=session_date,
                slippage_bps=slippage_bps,
                fee_model=fee_model,
                reason=str(decision["reason"]),
                gap=bool(decision.get("gap")),
                resolution=decision.get("resolution"),
                same_bar=same_bar and decision["reason"] == "stop",
            )
        )

    started = False
    deferred_resolution: str | None = None
    for bar in bars:
        t = _bar_time_et(bar)
        if t is None:
            continue
        if not started:
            if bar is fill_bar or (fill_ts and t.isoformat() == fill_ts):
                started = True
            else:
                continue
            decision = _fill_bar_decision(
                bar,
                buy=buy,
                target=sell,
                stop=stop,
                mode=mode,
                minute_bars=minute_bars,
            )
            if decision["action"] == "exit":
                return _finish(decision, bar, same_bar=True)
            if decision["action"] == "defer":
                deferred_resolution = decision.get("resolution")
            continue

        if t.time() >= FLATTEN_BEFORE:
            forced = _finish(
                {
                    "action": "exit",
                    "price": float(bar["open"]),
                    "reason": "eod_flatten",
                    "gap": False,
                    "resolution": "flatten_before_1555",
                },
                bar,
                same_bar=False,
            )
            forced["flatten_alert"] = True
            forced["detail"] = (
                f"{forced.get('detail', '')}; ALERT forced market sell before 15:55 ET"
            ).strip("; ")
            return forced

        decision = _later_bar_decision(bar, target=sell, stop=stop, mode=mode)
        if decision["action"] == "exit":
            if deferred_resolution and decision.get("resolution") == "later_bar":
                decision["resolution"] = f"{deferred_resolution}_then_later_bar"
            return _finish(decision, bar, same_bar=False)

    if when is not None and when.time() < FLATTEN_BEFORE:
        last = bars[-1]
        last_t = _bar_time_et(last)
        if last_t is None or last_t.time() < FLATTEN_BEFORE:
            return _tag(
                {
                    "scenario": "open_waiting_exit",
                    "filled": True,
                    "complete": False,
                    "fill_mode": mode,
                    "fill_ts": fill_ts,
                    "entry_price": _adverse_price(buy, "buy", slippage_bps),
                    "entry_price_raw": buy,
                    "exit_price": None,
                    "exit_reason": None,
                    "net_pnl": None,
                    "same_bar_resolution": deferred_resolution,
                    "detail": "Filled; waiting for target/stop/EOD",
                }
            )

    last = bars[-1]
    last_t = _bar_time_et(last)
    close_px = float(last["close"])
    base = {
        "fill_mode": mode,
        "fill_ts": fill_ts,
        "exit_ts": last_t.isoformat() if last_t else None,
        "detail": (
            f"Filled during {_window_label(entry_type)}; "
            "ALERT forced flatten so no position is held past the close"
        ),
    }
    priced = _priced_exit(
        base=base,
        buy=buy,
        exit_raw=close_px,
        shares=shares,
        buy_fee=buy_fee,
        sell_fee=sell_fee,
        session_date=session_date,
        slippage_bps=slippage_bps,
        fee_model=fee_model,
        reason="eod_flatten",
        gap=False,
        resolution=deferred_resolution or "eod_close",
        same_bar=False,
    )
    priced["scenario"] = "exit_eod_flatten"
    priced["flatten_alert"] = True
    return _tag(priced)
