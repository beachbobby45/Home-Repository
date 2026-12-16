"""Read-only Robinhood account snapshot from the private ia-results clone.

Stock Bot writes ``account_snapshot.json``. This module validates that file
and stores it through ``sync_account_snapshot``. It never places an order.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from investment_agent.broker.client import BrokerAccountSnapshot
from investment_agent.broker.sync import sync_account_snapshot
from investment_agent.execution.market_calendar import is_trading_day

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
SCHEMA_VERSION = 1
SOURCE = "robinhood_mcp"
SNAPSHOT_NAME = "account_snapshot.json"
EMPTY_MESSAGE = "Awaiting first Robinhood snapshot"
MARKET_STALE = timedelta(minutes=10)
OFF_HOURS_STALE = timedelta(hours=2)

_PII_KEYS = frozenset(
    {
        "ssn",
        "social_security",
        "social_security_number",
        "dob",
        "date_of_birth",
        "birth_date",
        "birthdate",
        "address",
        "street",
        "street_address",
        "mailing_address",
        "email",
        "phone",
        "phone_number",
        "full_name",
        "first_name",
        "last_name",
        "legal_name",
        "name",
    }
)
_ACCOUNT_KEY = re.compile(r"account", re.I)
_LONG_DIGIT_RUN = re.compile(r"\d{5,}")
_LAST4 = re.compile(r"^\d{4}$")
_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_ACCOUNT_TYPES = frozenset({"cash", "limited_margin", "margin"})
_SIDES = frozenset({"buy", "sell"})
# Order ids from the broker may be long digit strings. They are not account numbers.
_LONG_DIGIT_OK_KEYS = frozenset({"order_id"})
_SECRET_TEXT = re.compile(
    r"(?i)(?:\b(?:bearer|token|password|secret|api[_-]?key|authorization)\b\s*[=:]\s*\S+"
    r"|\bbearer\s+\S+"
    r"|ghp_[A-Za-z0-9]+"
    r"|github_pat_[A-Za-z0-9_]+"
    r"|sk-[A-Za-z0-9]+"
    r"|xox[baprs]-[A-Za-z0-9-]+)"
)
_HEAD = re.compile(r"[0-9a-fA-F]{7,64}")

# Last successful SQLite load in this process, keyed by connection and snapshot path.
# The paper worker still fast-forwards the clone every tick. It does not write the
# snapshot again until HEAD or the file bytes change. A new process loads once.
_LOADED_SNAPSHOTS: dict[str, str] = {}


class SnapshotRejected(ValueError):
    """The file is not a safe account snapshot. The message names no account number."""


def ia_results_dir(directory: Path | None = None) -> Path:
    if directory is not None:
        return Path(directory).expanduser()
    raw = os.environ.get("IA_RESULTS_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "ia-results"


def snapshot_file(directory: Path | None = None) -> Path:
    return ia_results_dir(directory) / SNAPSHOT_NAME


def db_error_is_locked(exc: BaseException) -> bool:
    """True when SQLite is busy or locked and a later tick can retry."""
    message = str(exc).lower()
    return "database is locked" in message or "busy" in message


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_log_text(text: str) -> str:
    """Redact secrets and mask digit runs longer than 4, keeping the last 4."""
    cleaned = " ".join(str(text).split())
    cleaned = _SECRET_TEXT.sub("[redacted]", cleaned)
    cleaned = _LONG_DIGIT_RUN.sub(lambda match: "***" + match.group(0)[-4:], cleaned)
    return cleaned[:300]


def format_snapshot_failure(prefix: str, exc: BaseException) -> str:
    """UTC timestamp plus a sanitized message. Never the exception type alone."""
    detail = sanitize_log_text(str(exc)).strip()
    if not detail or detail == type(exc).__name__:
        detail = "no safe detail was attached"
    return f"{_utc_stamp()} {prefix} ({type(exc).__name__}): {detail}"


def log_snapshot_failure(prefix: str, exc: BaseException) -> str:
    message = format_snapshot_failure(prefix, exc)
    logger.warning("%s", message)
    return message


def _busy_snapshot_result() -> dict[str, Any]:
    return {
        "ok": False,
        "reason": "busy",
        "warning": None,
        "retry": True,
    }


def in_market_hours(now: datetime) -> bool:
    """Regular session: a trading day from 9:30 ET inclusive to 16:00 ET exclusive."""
    et = _aware(now).astimezone(ET)
    if not is_trading_day(et.date()):
        return False
    minutes = et.hour * 60 + et.minute
    return (9 * 60 + 30) <= minutes < (16 * 60)


def snapshot_is_stale(as_of: datetime, now: datetime) -> bool:
    """True when the snapshot is older than 10 minutes in market hours, or 2 hours otherwise."""
    age = _aware(now) - _aware(as_of)
    limit = MARKET_STALE if in_market_hours(now) else OFF_HOURS_STALE
    return age > limit


def format_as_of_et(as_of: datetime) -> str:
    et = _aware(as_of).astimezone(ET)
    hour = int(et.strftime("%I"))
    return f"{et.strftime('%b')} {et.day}, {et.year}, {hour}:{et.strftime('%M %p')} ET"


def validate_snapshot(data: Any) -> dict[str, Any]:
    """Return a normalized snapshot or raise SnapshotRejected. Does not touch the database."""
    if not isinstance(data, dict):
        raise SnapshotRejected("account snapshot must be a JSON object")
    _reject_pii_and_long_account_numbers(data)
    if type(data.get("schema_version")) is not int or data.get("schema_version") != SCHEMA_VERSION:
        raise SnapshotRejected("schema_version must be 1")
    if data.get("source") != SOURCE:
        raise SnapshotRejected("source must be robinhood_mcp")
    as_of = _parse_time(data.get("as_of"), "as_of")
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        raise SnapshotRejected("accounts must be a list")
    example = data.get("example", False)
    if not isinstance(example, bool):
        raise SnapshotRejected("example must be a boolean")
    label = data.get("label")
    if label is not None and not isinstance(label, str):
        raise SnapshotRejected("label must be a string")
    normalized_accounts = [_normalize_account(item) for item in accounts]
    role_ids = _role_ids(normalized_accounts)
    as_of_z = _utc_z(as_of)
    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of_z,
        "as_of_dt": as_of,
        "source": SOURCE,
        "example": example,
        "label": label,
        "accounts": [
            {**account, "external_account_id": role_id}
            for account, role_id in zip(normalized_accounts, role_ids)
        ],
    }


def _clone_directory(directory: Path | None, file_path: Path) -> Path:
    if directory is not None:
        return Path(directory).expanduser()
    return file_path.parent


def _clone_head(directory: Path) -> str | None:
    """HEAD of the local clone.

    Empty string means this directory is not a git repo, so the file hash is
    enough. None means it is a repo but HEAD could not be read, so the caller
    must load instead of trusting a cached fingerprint.
    """
    if not (directory / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    head = (proc.stdout or "").strip()
    if proc.returncode != 0 or not _HEAD.fullmatch(head):
        return None
    return head


def _fingerprint(directory: Path, content: bytes) -> str | None:
    head = _clone_head(directory)
    if head is None:
        return None
    digest = hashlib.sha256(content).hexdigest()
    return f"{head}:{digest}"


def _fingerprint_of_file(directory: Path | None, file_path: Path) -> str | None:
    try:
        content = file_path.read_bytes()
    except OSError:
        return None
    return _fingerprint(_clone_directory(directory, file_path), content)


def _snapshot_cache_key(conn: sqlite3.Connection, file_path: Path) -> str:
    """Identity of this connection plus the snapshot path. Does not touch SQLite.

    A new connection loads once. The paper worker keeps one connection open,
    so later ticks can skip the write without taking a lock during ingest.
    """
    return f"{id(conn)}|{file_path.resolve()}"


def load_account_snapshot(
    conn: sqlite3.Connection,
    *,
    directory: Path | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Validate and store the snapshot. A missing or invalid file returns a warning and does not raise.

    A locked or busy database returns ``reason="busy"`` and does not log.
    """
    file_path = path or snapshot_file(directory)
    clone = _clone_directory(directory, file_path)
    try:
        if not file_path.is_file():
            warning = "account snapshot file is missing"
            logger.warning("%s (%s)", warning, file_path)
            return {"ok": False, "reason": "missing", "warning": warning}
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            message = log_snapshot_failure("account snapshot load failed", exc)
            return {"ok": False, "reason": "invalid", "warning": message}
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            warning = "account snapshot is not valid JSON"
            logger.warning(warning)
            return {"ok": False, "reason": "invalid", "warning": warning}
        try:
            validated = validate_snapshot(payload)
        except SnapshotRejected as exc:
            logger.warning("account snapshot refused: %s", exc)
            return {"ok": False, "reason": "invalid", "warning": str(exc)}
        result = _apply_snapshot(conn, validated)
        result["fingerprint"] = _fingerprint(clone, raw_bytes)
        return result
    except sqlite3.OperationalError as exc:
        if db_error_is_locked(exc):
            return _busy_snapshot_result()
        message = log_snapshot_failure("account snapshot load failed", exc)
        return {"ok": False, "reason": "invalid", "warning": message}
    except Exception as exc:
        message = log_snapshot_failure("account snapshot load failed", exc)
        return {"ok": False, "reason": "invalid", "warning": message}


def pull_ia_results(directory: Path | None = None) -> dict[str, Any]:
    """Fast-forward the local ia-results clone. Quiet when the repo is not there yet."""
    script = Path(__file__).resolve().parents[3] / "scripts" / "pull_ia_results.sh"
    env = os.environ.copy()
    if directory is not None:
        env["IA_RESULTS_DIR"] = str(Path(directory).expanduser())
    try:
        proc = subprocess.run(
            ["bash", str(script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        message = log_snapshot_failure("ia-results pull failed", exc)
        return {"ok": False, "warning": message}
    err = (proc.stderr or "").strip()
    if err:
        logger.warning("%s ia-results: %s", _utc_stamp(), sanitize_log_text(err.splitlines()[-1]))
    if proc.returncode != 0:
        detail = sanitize_log_text(err) if err else "ia-results pull failed"
        return {"ok": False, "warning": f"{_utc_stamp()} {detail}"}
    return {"ok": True, "warning": sanitize_log_text(err) if err else None}


def pull_and_load_ia_results(
    conn: sqlite3.Connection,
    *,
    directory: Path | None = None,
) -> dict[str, Any]:
    """Pull the private repo, then load the snapshot when it changed. Never raises.

    The clone is still fast-forwarded every call. SQLite is left alone when this
    process already loaded the same HEAD and the same snapshot bytes.
    """
    try:
        pulled = pull_ia_results(directory)
        file_path = snapshot_file(directory)
        cache_key = _snapshot_cache_key(conn, file_path)
        current = _fingerprint_of_file(directory, file_path)
        if current is not None and current == _LOADED_SNAPSHOTS.get(cache_key):
            return {
                "ok": True,
                "reason": None,
                "warning": None,
                "unchanged": True,
                "skipped_reload": True,
                "idempotent": True,
                "pull": pulled,
            }
        loaded = load_account_snapshot(conn, directory=directory, path=file_path)
        loaded["pull"] = pulled
        if loaded.get("retry") or loaded.get("reason") == "busy":
            return loaded
        fingerprint = loaded.get("fingerprint")
        if loaded.get("ok") and isinstance(fingerprint, str) and fingerprint:
            _LOADED_SNAPSHOTS[cache_key] = fingerprint
        return loaded
    except sqlite3.OperationalError as exc:
        if db_error_is_locked(exc):
            return _busy_snapshot_result()
        message = log_snapshot_failure("ia-results pull and load failed", exc)
        return {"ok": False, "reason": "invalid", "warning": message}
    except Exception as exc:
        message = log_snapshot_failure("ia-results pull and load failed", exc)
        return {"ok": False, "reason": "invalid", "warning": message}


def robinhood_mirror(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Read the latest stored Robinhood snapshots for the Account tab. Read only."""
    clock = _aware(now) if now is not None else datetime.now(timezone.utc)
    rows = conn.execute(
        """
        SELECT
          a.external_account_id, a.nickname, a.account_type, a.is_agentic, a.is_default,
          a.account_last4, a.label,
          b.captured_at, b.equity, b.cash, b.buying_power, b.portfolio_value,
          b.settled_cash, b.unsettled_cash, b.snapshot_as_of, b.raw_json,
          b.broker_account_id
        FROM broker_accounts a
        JOIN broker_balances b ON b.broker_account_id = a.id
        WHERE b.snapshot_as_of IS NOT NULL
          AND b.id = (
            SELECT b2.id FROM broker_balances b2
            WHERE b2.broker_account_id = a.id AND b2.snapshot_as_of IS NOT NULL
            ORDER BY b2.snapshot_as_of DESC, b2.id DESC
            LIMIT 1
          )
        """
    ).fetchall()
    if not rows:
        return _empty_mirror()

    accounts = [_account_view(conn, row) for row in rows]
    accounts.sort(key=lambda item: (not item["is_agentic"], not item["is_default"], item["nickname"].lower()))
    selected_id = account_id if any(item["external_account_id"] == account_id for item in accounts) else None
    if selected_id is None:
        selected_id = accounts[0]["external_account_id"]
    selected = next(item for item in accounts if item["external_account_id"] == selected_id)
    as_of = _parse_time(selected["as_of"], "as_of")
    stale = snapshot_is_stale(as_of, clock)
    example = any(item["example"] for item in accounts)
    label = next((item["example_label"] for item in accounts if item["example_label"]), None)
    return {
        "ok": True,
        "empty": False,
        "message": None,
        "header": f"Robinhood as of {format_as_of_et(as_of)}",
        "as_of": _utc_z(as_of),
        "as_of_et": format_as_of_et(as_of),
        "stale": stale,
        "stale_message": _stale_message(stale, clock),
        "example": example,
        "example_label": label,
        "read_only": True,
        "accounts": accounts,
        "selected_id": selected_id,
    }


def _empty_mirror() -> dict[str, Any]:
    return {
        "ok": True,
        "empty": True,
        "message": EMPTY_MESSAGE,
        "header": "Robinhood as of —",
        "as_of": None,
        "as_of_et": None,
        "stale": False,
        "stale_message": None,
        "example": False,
        "example_label": None,
        "read_only": True,
        "accounts": [],
        "selected_id": None,
    }


def _stale_message(stale: bool, now: datetime) -> str | None:
    if not stale:
        return None
    if in_market_hours(now):
        return "This snapshot is more than 10 minutes old (market hours)."
    return "This snapshot is more than 2 hours old (off hours)."


def _apply_snapshot(conn: sqlite3.Connection, validated: dict[str, Any]) -> dict[str, Any]:
    conn.execute("SAVEPOINT ia_snapshot")
    try:
        ordered = sorted(
            validated["accounts"],
            key=lambda item: (bool(item["is_agentic"]), bool(item["is_default"])),
        )
        results = []
        for account in ordered:
            snap = _to_broker_snapshot(account, validated)
            results.append(
                sync_account_snapshot(
                    conn,
                    snap,
                    session_date_et=validated["as_of_dt"].astimezone(ET).strftime("%Y-%m-%d"),
                )
            )
        conn.execute("RELEASE SAVEPOINT ia_snapshot")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT ia_snapshot")
        conn.execute("RELEASE SAVEPOINT ia_snapshot")
        raise
    skipped = bool(results) and all(item.get("skipped") for item in results)
    return {
        "ok": True,
        "reason": None,
        "warning": None,
        "as_of": validated["as_of"],
        "accounts": len(results),
        "idempotent": skipped,
        "results": results,
    }


def _to_broker_snapshot(account: dict[str, Any], validated: dict[str, Any]) -> BrokerAccountSnapshot:
    balances = account["balances"]
    day = validated["as_of_dt"].astimezone(ET).strftime("%Y-%m-%d")
    raw = {
        "source": SOURCE,
        "schema_version": validated["schema_version"],
        "example": validated["example"],
        "label": validated["label"],
        "as_of": validated["as_of"],
    }
    positions = [
        {
            "ticker": pos["symbol"],
            "qty": pos["quantity"],
            "avg_cost": pos["avg_cost"],
            "market_value": pos["market_value"],
            "last_price": pos["last_price"],
            "day_return_dollars": pos["day_return_dollars"],
            "day_return_pct": pos["day_return_pct"],
            "total_return_dollars": pos["total_return_dollars"],
            "total_return_pct": pos["total_return_pct"],
        }
        for pos in account["positions"]
    ]
    orders = [
        {
            "external_order_id": order["order_id"],
            "ticker": order["symbol"],
            "side": order["side"],
            "order_type": order["type"],
            "status": order["state"],
            "qty": order["quantity"],
            "filled_qty": order["filled_quantity"],
            "avg_fill_price": order["avg_fill_price"],
            "limit_price": order["limit_price"],
            "stop_price": order["stop_price"],
            "created_at": order["created_at"],
            "updated_at": order["updated_at"],
            "session_date_et": day,
        }
        for order in account["orders"]
    ]
    return BrokerAccountSnapshot(
        external_account_id=account["external_account_id"],
        equity=balances["equity"],
        cash=balances["cash"],
        buying_power=balances["buying_power"],
        positions=positions,
        open_orders=orders,
        fills=[],
        raw=raw,
        is_paper=False,
        portfolio_value=balances["portfolio_value"],
        settled_cash=balances["settled_cash"],
        unsettled_cash=balances["unsettled_cash"],
        snapshot_as_of=validated["as_of"],
        value_history=account["value_history"],
        nickname=account["nickname"],
        account_type=account["type"],
        is_agentic=account["is_agentic"],
        is_default=account["is_default"],
        account_last4=account["account_last4"],
    )


def _account_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    raw = _loads_object(row["raw_json"])
    as_of = row["snapshot_as_of"]
    positions = [
        {
            "symbol": pos["ticker"],
            "quantity": pos["qty"],
            "avg_cost": pos["avg_cost"],
            "last_price": pos["last_price"],
            "market_value": pos["market_value"],
            "day_return_dollars": pos["day_return_dollars"],
            "day_return_pct": pos["day_return_pct"],
            "total_return_dollars": pos["total_return_dollars"],
            "total_return_pct": pos["total_return_pct"],
        }
        for pos in conn.execute(
            """
            SELECT * FROM broker_positions
            WHERE broker_account_id = ? AND captured_at = ?
            ORDER BY ticker
            """,
            (row["broker_account_id"], row["captured_at"]),
        )
    ]
    orders = []
    for order in conn.execute(
        """
        SELECT * FROM broker_orders
        WHERE broker_account_id = ?
        """,
        (row["broker_account_id"],),
    ):
        created = _parse_time(order["created_at"], "created_at")
        orders.append(
            (
                created,
                {
                    "order_id": order["external_order_id"],
                    "symbol": order["ticker"],
                    "side": order["side"],
                    "type": order["order_type"],
                    "quantity": order["qty"],
                    "filled_quantity": order["filled_qty"],
                    "avg_fill_price": order["avg_fill_price"],
                    "limit_price": order["limit_price"],
                    "stop_price": order["stop_price"],
                    "state": order["status"],
                    "created_at": order["created_at"],
                    "updated_at": order["updated_at"],
                },
            )
        )
    orders.sort(key=lambda item: item[0], reverse=True)
    history = [
        {"ts": point["ts"], "portfolio_value": point["portfolio_value"]}
        for point in conn.execute(
            """
            SELECT ts, portfolio_value FROM broker_value_history
            WHERE broker_account_id = ?
            ORDER BY ts
            """,
            (row["broker_account_id"],),
        )
    ]
    return {
        "external_account_id": row["external_account_id"],
        "nickname": row["nickname"] or row["label"] or row["external_account_id"],
        "account_last4": row["account_last4"],
        "type": row["account_type"],
        "is_agentic": bool(row["is_agentic"]),
        "is_default": bool(row["is_default"]),
        "read_only": True,
        "as_of": as_of,
        "example": bool(raw.get("example")),
        "example_label": raw.get("label") if isinstance(raw.get("label"), str) else None,
        "balances": {
            "portfolio_value": row["portfolio_value"],
            "equity": row["equity"],
            "cash": row["cash"],
            "settled_cash": row["settled_cash"],
            "unsettled_cash": row["unsettled_cash"],
            "buying_power": row["buying_power"],
        },
        "positions": positions,
        "orders": [item[1] for item in orders],
        "value_history": history,
    }


def _loads_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalize_account(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise SnapshotRejected("each account must be an object")
    last4 = item.get("account_last4")
    if not isinstance(last4, str) or not _LAST4.match(last4.strip()):
        raise SnapshotRejected("account_last4 must be exactly 4 digits")
    nickname = item.get("nickname")
    if not isinstance(nickname, str) or not nickname.strip() or len(nickname) > 80:
        raise SnapshotRejected("nickname is required")
    if _LONG_DIGIT_RUN.search(nickname):
        raise SnapshotRejected("account number longer than 4 digits is not allowed")
    account_type = item.get("type")
    if account_type not in _ACCOUNT_TYPES:
        raise SnapshotRejected("type must be cash, limited_margin, or margin")
    if not isinstance(item.get("is_agentic"), bool) or not isinstance(item.get("is_default"), bool):
        raise SnapshotRejected("is_agentic and is_default must be booleans")
    balances = _normalize_balances(item.get("balances"))
    positions = item.get("positions")
    orders = item.get("orders")
    history = item.get("value_history")
    if not isinstance(positions, list) or not isinstance(orders, list) or not isinstance(history, list):
        raise SnapshotRejected("positions, orders, and value_history must be lists")
    return {
        "account_last4": last4.strip(),
        "nickname": nickname.strip(),
        "type": account_type,
        "is_agentic": item["is_agentic"],
        "is_default": item["is_default"],
        "balances": balances,
        "positions": [_normalize_position(pos) for pos in positions],
        "orders": [_normalize_order(order) for order in orders],
        "value_history": [_normalize_history(point) for point in history],
    }


def _normalize_balances(balances: Any) -> dict[str, float]:
    if not isinstance(balances, dict):
        raise SnapshotRejected("balances must be an object")
    keys = (
        "portfolio_value",
        "equity",
        "cash",
        "settled_cash",
        "unsettled_cash",
        "buying_power",
    )
    return {key: _number(balances.get(key), key) for key in keys}


def _normalize_position(pos: Any) -> dict[str, Any]:
    if not isinstance(pos, dict):
        raise SnapshotRejected("each position must be an object")
    symbol = _symbol(pos.get("symbol"))
    return {
        "symbol": symbol,
        "quantity": _number(pos.get("quantity"), "quantity"),
        "avg_cost": _number(pos.get("avg_cost"), "avg_cost"),
        "last_price": _number(pos.get("last_price"), "last_price"),
        "market_value": _number(pos.get("market_value"), "market_value"),
        "day_return_dollars": _number_or_none(pos.get("day_return_dollars"), "day_return_dollars"),
        "day_return_pct": _number_or_none(pos.get("day_return_pct"), "day_return_pct"),
        "total_return_dollars": _number_or_none(pos.get("total_return_dollars"), "total_return_dollars"),
        "total_return_pct": _number_or_none(pos.get("total_return_pct"), "total_return_pct"),
    }


def _normalize_order(order: Any) -> dict[str, Any]:
    if not isinstance(order, dict):
        raise SnapshotRejected("each order must be an object")
    order_id = order.get("order_id")
    if not isinstance(order_id, str) or not order_id.strip() or len(order_id) > 80:
        raise SnapshotRejected("order_id is required")
    side = order.get("side")
    if not isinstance(side, str) or side.strip().lower() not in _SIDES:
        raise SnapshotRejected("order side must be buy or sell")
    order_type = order.get("type")
    state = order.get("state")
    if not isinstance(order_type, str) or not order_type.strip():
        raise SnapshotRejected("order type is required")
    if not isinstance(state, str) or not state.strip():
        raise SnapshotRejected("order state is required")
    created = _parse_time(order.get("created_at"), "created_at")
    updated = _parse_time(order.get("updated_at"), "updated_at")
    return {
        "order_id": order_id.strip(),
        "symbol": _symbol(order.get("symbol")),
        "side": side.strip().lower(),
        "type": order_type.strip(),
        "quantity": _number(order.get("quantity"), "quantity"),
        "filled_quantity": _number(order.get("filled_quantity"), "filled_quantity"),
        "avg_fill_price": _number_or_none(order.get("avg_fill_price"), "avg_fill_price"),
        "limit_price": _number_or_none(order.get("limit_price"), "limit_price"),
        "stop_price": _number_or_none(order.get("stop_price"), "stop_price"),
        "state": state.strip(),
        "created_at": _utc_z(created),
        "updated_at": _utc_z(updated),
    }


def _normalize_history(point: Any) -> dict[str, Any]:
    if not isinstance(point, dict):
        raise SnapshotRejected("each value_history point must be an object")
    ts = _parse_time(point.get("ts"), "ts")
    return {"ts": _utc_z(ts), "portfolio_value": _number(point.get("portfolio_value"), "portfolio_value")}


def _symbol(value: Any) -> str:
    if not isinstance(value, str):
        raise SnapshotRejected("symbol is required")
    symbol = value.strip().upper()
    if not _SYMBOL.match(symbol):
        raise SnapshotRejected("symbol is not a ticker")
    return symbol


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SnapshotRejected(f"{field} must be a number")
    return float(value)


def _number_or_none(value: Any, field: str) -> float | None:
    if value is None:
        return None
    return _number(value, field)


def _parse_time(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SnapshotRejected(f"{field} must be an ISO timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SnapshotRejected(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise SnapshotRejected(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _role_ids(accounts: list[dict[str, Any]]) -> list[str]:
    used: set[str] = set()
    ids: list[str] = []
    for account in accounts:
        if account["is_agentic"]:
            base = "agentic"
        elif account["is_default"]:
            base = "default"
        else:
            base = f"other-{account['account_last4']}"
        candidate = base
        n = 2
        while candidate in used:
            candidate = f"{base}-{n}"
            n += 1
        used.add(candidate)
        ids.append(candidate)
    return ids


def _reject_pii_and_long_account_numbers(obj: Any, key: str = "") -> None:
    if isinstance(obj, dict):
        for raw_key, value in obj.items():
            name = str(raw_key)
            lowered = name.lower()
            if lowered in _PII_KEYS:
                raise SnapshotRejected("snapshot contains personal data and was refused")
            if _ACCOUNT_KEY.search(name) and not isinstance(value, (dict, list)):
                _reject_long_account_value(value)
            _reject_pii_and_long_account_numbers(value, lowered)
        return
    if isinstance(obj, list):
        for item in obj:
            _reject_pii_and_long_account_numbers(item, key)
        return
    if (
        isinstance(obj, str)
        and key not in _LONG_DIGIT_OK_KEYS
        and obj.strip().isdigit()
        and len(obj.strip()) > 4
    ):
        raise SnapshotRejected("account number longer than 4 digits is not allowed")


def _reject_long_account_value(value: Any) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if abs(value) > 9999:
            raise SnapshotRejected("account number longer than 4 digits is not allowed")
        return
    if isinstance(value, str) and _LONG_DIGIT_RUN.search(value):
        raise SnapshotRejected("account number longer than 4 digits is not allowed")


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _utc_z(value: datetime) -> str:
    return _aware(value).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
