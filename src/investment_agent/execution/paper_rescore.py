"""Re-score stored paper fills under honest rules and compare to the logged result.

The live Mac database is not in the repo. This module rescores whatever
``paper_session_logs`` are in the connection. Pass ``bars_for`` when 5-minute
bars are not stored on the log payload. Without bars, the row is reported from
the stored (old) outcome only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

from investment_agent.execution.paper_ledger import ACCOUNT_GATE, list_session_logs
from investment_agent.execution.paper_sim import (
    ENTRY_TYPE_STANDARD,
    RULES_HONEST,
    RULES_LEGACY,
    simulate_round_trip_5m,
)

BarsFn = Callable[[str, str], list[dict] | None]


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("payload_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _is_win(net: float | None, scenario: str | None) -> bool:
    if net is None:
        return False
    if scenario and "target" in scenario:
        return True
    return float(net) > 0


def rescore_logged_fills(
    conn: sqlite3.Connection,
    *,
    bars_for: BarsFn | None = None,
    minute_bars_for: BarsFn | None = None,
    account_name: str | None = ACCOUNT_GATE,
    since: str | None = None,
) -> dict[str, Any]:
    """Compare stored fills with a legacy re-sim and an honest re-sim."""
    logs = list_session_logs(conn, account_name=account_name, since=since, limit=500)
    filled = [row for row in logs if row.get("filled")]
    rows_out: list[dict[str, Any]] = []
    old_nets: list[float] = []
    new_nets: list[float] = []
    legacy_nets: list[float] = []
    same_bar_old = 0
    same_bar_new = 0
    missing_bars = 0

    for row in filled:
        net = row.get("net_pnl")
        scenario = row.get("scenario") or ""
        if net is not None:
            old_nets.append(float(net))
        if str(scenario).startswith("exit_target_same_bar"):
            same_bar_old += 1
        payload = _payload(row)
        ticker = str(row.get("ticker") or "")
        day = str(row.get("session_date_et") or "")[:10]
        bars = payload.get("bars") if isinstance(payload.get("bars"), list) else None
        if bars is None and bars_for is not None and ticker:
            bars = bars_for(ticker, day)
        minutes = None
        if minute_bars_for is not None and ticker:
            minutes = minute_bars_for(ticker, day)
        entry_type = str(payload.get("entry_type") or row.get("entry_type") or ENTRY_TYPE_STANDARD)
        item: dict[str, Any] = {
            "session_date_et": day,
            "account_name": row.get("account_name"),
            "ticker": ticker or None,
            "stored_scenario": scenario or None,
            "stored_exit_reason": row.get("exit_reason"),
            "stored_net_pnl": None if net is None else float(net),
            "stored_same_bar_target": str(scenario).startswith("exit_target_same_bar"),
        }
        if not bars or row.get("entry_price") is None or row.get("shares") is None:
            missing_bars += 1
            item["rescored"] = False
            item["detail"] = "no 5m bars available to resimulate"
            rows_out.append(item)
            continue
        buy = float(
            payload.get("limit_buy")
            or payload.get("entry_price_raw")
            or row["entry_price"]
        )
        sell = float(payload.get("limit_sell") or payload.get("sell") or 0)
        stop = float(payload.get("stop") or 0)
        # Session logs store the fill price, which under legacy equals the limit.
        if sell <= 0 or stop <= 0:
            # Recover target/stop from the stored plan when the log only has the fill.
            plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else {}
            legs = plan.get("legs") if isinstance(plan, dict) else None
            leg = legs[0] if isinstance(legs, list) and legs else {}
            if sell <= 0:
                sell = float(leg.get("limit_sell") or buy * 1.015)
            if stop <= 0:
                stop = float(leg.get("stop") or buy * 0.9925)
        shares = int(row["shares"])
        buy_fee = float(payload.get("buy_fee") or 0)
        sell_fee = float(payload.get("sell_fee") or 0)
        legacy = simulate_round_trip_5m(
            bars,
            buy=buy,
            sell=sell,
            stop=stop,
            shares=shares,
            buy_fee=buy_fee,
            sell_fee=sell_fee,
            fill_mode=payload.get("fill_mode"),
            rules=RULES_LEGACY,
            entry_type=entry_type,
            session_date=day,
        )
        honest = simulate_round_trip_5m(
            bars,
            buy=buy,
            sell=sell,
            stop=stop,
            shares=shares,
            buy_fee=buy_fee,
            sell_fee=sell_fee,
            fill_mode=payload.get("fill_mode"),
            rules=RULES_HONEST,
            entry_type=entry_type,
            minute_bars=minutes,
            session_date=day,
        )
        if legacy.get("net_pnl") is not None and legacy.get("filled"):
            legacy_nets.append(float(legacy["net_pnl"]))
        if honest.get("net_pnl") is not None and honest.get("filled"):
            new_nets.append(float(honest["net_pnl"]))
        new_scenario = honest.get("scenario") or ""
        if str(new_scenario).startswith("exit_target_same_bar"):
            same_bar_new += 1
        item.update(
            {
                "rescored": True,
                "legacy_scenario": legacy.get("scenario"),
                "legacy_exit_reason": legacy.get("exit_reason"),
                "legacy_net_pnl": legacy.get("net_pnl"),
                "new_scenario": honest.get("scenario"),
                "new_exit_reason": honest.get("exit_reason"),
                "new_net_pnl": honest.get("net_pnl"),
                "new_same_bar_resolution": honest.get("same_bar_resolution"),
                "new_entry_type": honest.get("entry_type"),
                "delta_net_pnl": (
                    None
                    if honest.get("net_pnl") is None or net is None
                    else round(float(honest["net_pnl"]) - float(net), 2)
                ),
            }
        )
        rows_out.append(item)

    def _sum(values: list[float]) -> float:
        return round(sum(values), 2)

    def _wins(values: list[float]) -> int:
        return sum(1 for value in values if value > 0)

    return {
        "ok": True,
        "account_name": account_name,
        "fills_stored": len(filled),
        "fills_rescored": len(filled) - missing_bars,
        "fills_missing_bars": missing_bars,
        "same_bar_target_wins_stored": same_bar_old,
        "same_bar_target_wins_new": same_bar_new,
        "stored": {
            "fills": len(old_nets),
            "wins": _wins(old_nets),
            "total_net_pnl": _sum(old_nets),
        },
        "legacy_resim": {
            "fills": len(legacy_nets),
            "wins": _wins(legacy_nets),
            "total_net_pnl": _sum(legacy_nets),
        },
        "honest": {
            "fills": len(new_nets),
            "wins": _wins(new_nets),
            "total_net_pnl": _sum(new_nets),
        },
        "rows": rows_out,
        "policy": (
            "Honest rules do not book exit_target_same_bar_as_fill. "
            "1-minute bars resolve the bar when supplied; otherwise a same-bar "
            "stop is stop-first and a same-bar target waits for a later bar or the close."
        ),
    }
