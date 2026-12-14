"""Store and compare local portfolio snapshots without querying the broker."""

import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .analytics import _decimal, _number, _rounded, _timestamp
from .data_paths import DATA_DIR


DEFAULT_HISTORY_PATH = DATA_DIR / "portfolio-history.sqlite3"
BALANCE_FIELDS = ("account_value", "cash", "buying_power")
ASSET_CLASSES = ("equity", "options", "crypto", "futures", "event_contracts", "fixed_income", "mutual_funds")
POSITION_FIELDS = (
    "quantity", "average_cost_per_share", "price", "last_price", "last_price_change_pct",
    "day_pnl_estimate", "market_value", "estimated_account_weight_pct", "unrealized_pnl", "unrealized_pnl_pct",
)


def _account_suffix(value: object) -> str:
    if not isinstance(value, str) or len(value) != 4 or not value.isascii() or not value.isalnum():
        raise ValueError("A snapshot requires a masked four-character account suffix.")
    return value.upper()


def _selected_snapshot(snapshot: Mapping[str, Any]) -> dict:
    """Persist the normalized report fields only, never the broker's raw response."""
    equities = snapshot["equities"]
    return {
        "currency": snapshot.get("currency"),
        **{field: _number(_decimal(snapshot.get(field))) for field in BALANCE_FIELDS},
        "broker_asset_values": {
            field: _number(_decimal(snapshot.get("broker_asset_values", {}).get(field)))
            for field in ASSET_CLASSES if field in snapshot.get("broker_asset_values", {})
        },
        "equities": {
            "price_basis": equities.get("price_basis"),
            "close_date": equities.get("close_date"),
            "market_value": _number(_decimal(equities.get("market_value"))),
            "unrealized_pnl": _number(_decimal(equities.get("unrealized_pnl"))),
            "positions": [
                {
                    "symbol": row["symbol"],
                    "type": row.get("type"),
                    "price_as_of": row.get("price_as_of"),
                    "last_price_at": row.get("last_price_at"),
                    **{field: _number(_decimal(row.get(field))) for field in POSITION_FIELDS},
                }
                for row in equities["positions"]
            ],
        },
    }


def save_snapshot(
    snapshot: Mapping[str, Any],
    *,
    path: Path = DEFAULT_HISTORY_PATH,
    captured_at: datetime | None = None,
    execution_id: str | None = None,
) -> dict:
    """Append an atomic snapshot and return its envelope and local ID."""
    account_last4 = _account_suffix(snapshot.get("account_last4"))
    when = captured_at if captured_at is not None else datetime.now(timezone.utc)
    if when.utcoffset() is None:
        raise ValueError("Capture time must include a time zone.")
    timestamp = when.astimezone(timezone.utc).isoformat(timespec="microseconds")
    data = _selected_snapshot(snapshot)
    encoded = json.dumps(data, allow_nan=False)

    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY,
                account_last4 TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                snapshot TEXT NOT NULL
            )
        """)
        if execution_id is not None:
            connection.execute("""CREATE TABLE IF NOT EXISTS scheduled_captures (
                execution_id TEXT PRIMARY KEY, snapshot_id INTEGER NOT NULL UNIQUE
                REFERENCES portfolio_snapshots(id)
            )""")
            row = connection.execute("""SELECT id,account_last4,captured_at,snapshot FROM portfolio_snapshots
                JOIN scheduled_captures ON snapshot_id=id WHERE execution_id=?""", (execution_id,)).fetchone()
            if row:
                return {"id": row[0], "account_last4": row[1], "captured_at": row[2], "snapshot": json.loads(row[3])}
        cursor = connection.execute(
            "INSERT INTO portfolio_snapshots (account_last4, captured_at, snapshot) VALUES (?, ?, ?)",
            (account_last4, timestamp, encoded),
        )
        snapshot_id = cursor.lastrowid
        if execution_id is not None:
            connection.execute("INSERT INTO scheduled_captures VALUES (?,?)", (execution_id, snapshot_id))
    return {"id": snapshot_id, "account_last4": account_last4, "captured_at": timestamp, "snapshot": data}


def list_snapshots(*, path: Path = DEFAULT_HISTORY_PATH, account_last4: str | None = None) -> list[dict]:
    """Return newest-first snapshots, optionally for one account suffix."""
    path = Path(path).resolve()
    if not path.exists():
        return []
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        initialized = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portfolio_snapshots'"
        ).fetchone()
        if not initialized:
            return []
        query = "SELECT id, account_last4, captured_at, snapshot FROM portfolio_snapshots"
        params = ()
        if account_last4 is not None:
            query += " WHERE account_last4 = ?"
            params = (_account_suffix(account_last4),)
        query += " ORDER BY captured_at DESC, id DESC"
        return [
            {"id": snapshot_id, "account_last4": account, "captured_at": captured_at, "snapshot": json.loads(data)}
            for snapshot_id, account, captured_at, data in connection.execute(query, params)
        ]


def _change(before: object, after: object, *, quantity: bool = False) -> dict:
    first, last = _decimal(before), _decimal(after)
    render = _number if quantity else _rounded
    return {
        "before": render(first),
        "after": render(last),
        "change": render(last - first) if first is not None and last is not None else None,
    }


def _position_map(snapshot: Mapping[str, Any]) -> dict:
    return {(row["symbol"], row.get("type")): row for row in snapshot["equities"]["positions"]}


def compare_snapshots(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict:
    """Compare two captures for the same account in chronological order."""
    account = _account_suffix(before.get("account_last4"))
    if _account_suffix(after.get("account_last4")) != account:
        raise ValueError("Snapshots must be from the same account.")
    earlier = _timestamp(before.get("captured_at"))
    later = _timestamp(after.get("captured_at"))
    if earlier is None or later is None or (earlier, before["id"]) >= (later, after["id"]):
        raise ValueError("Select the earlier snapshot first and the later snapshot second.")
    first, last = before["snapshot"], after["snapshot"]
    currency = first.get("currency")
    if not currency or currency != last.get("currency"):
        raise ValueError("Snapshots must use the same known currency.")
    earlier_equities, later_equities = first["equities"], last["equities"]
    if earlier_equities.get("price_basis") != later_equities.get("price_basis"):
        raise ValueError("Equity valuations must use the same price basis.")

    earlier_positions, later_positions = _position_map(first), _position_map(last)
    absent = {"quantity": "0", "market_value": "0", "estimated_account_weight_pct": "0"}
    positions = []
    for symbol, position_type in sorted(earlier_positions.keys() | later_positions.keys(), key=lambda k: (k[0], k[1] or "")):
        key = (symbol, position_type)
        prior = earlier_positions.get(key, absent)
        current = later_positions.get(key, absent)
        status = "added" if prior is absent else "removed" if current is absent else "held"
        positions.append({
            "symbol": symbol,
            "type": position_type,
            "status": status,
            "quantity": _change(prior.get("quantity"), current.get("quantity"), quantity=True),
            "market_value": _change(prior.get("market_value"), current.get("market_value")),
            "weight_pct": _change(prior.get("estimated_account_weight_pct"), current.get("estimated_account_weight_pct")),
        })

    return {
        "account_last4": account,
        "currency": currency,
        "before": {"id": before["id"], "captured_at": before["captured_at"], "close_date": earlier_equities.get("close_date")},
        "after": {"id": after["id"], "captured_at": after["captured_at"], "close_date": later_equities.get("close_date")},
        "balances": {field: _change(first.get(field), last.get(field)) for field in BALANCE_FIELDS},
        "open_equity_unrealized_pnl": _change(earlier_equities.get("unrealized_pnl"), later_equities.get("unrealized_pnl")),
        "positions": positions,
        "notes": [
            "Account value change is a balance change. Investment return requires external cash flows and their timing.",
            "Weight changes are in percentage points. Position changes can reflect trades, transfers, or corporate actions.",
            "Open equity P&L compares the holdings present at each capture. It excludes realized trades and is not period P&L.",
        ],
    }
