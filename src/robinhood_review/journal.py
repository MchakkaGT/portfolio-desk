"""Keep a local record of investment decisions and follow-up reviews."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo

from .data_paths import DATA_DIR


DEFAULT_DB = DATA_DIR / "decision_journal.sqlite3"
EASTERN = ZoneInfo("America/New_York")
ACTIONS = ("buy", "add", "hold", "trim", "sell", "pass")
ASSESSMENTS = ("followed", "mixed", "deviated")
SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    decided_on TEXT NOT NULL,
    retrospective INTEGER NOT NULL CHECK (retrospective IN (0, 1)),
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    thesis TEXT NOT NULL,
    invalidation TEXT NOT NULL,
    review_on TEXT NOT NULL,
    reference_price TEXT,
    size_usd TEXT,
    risk_usd TEXT
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    decision_id INTEGER NOT NULL REFERENCES decisions(id),
    recorded_at TEXT NOT NULL,
    observed_on TEXT NOT NULL,
    observed_price TEXT,
    realized_pnl TEXT,
    process TEXT,
    notes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_decision ON reviews(decision_id, id);
"""


def _now():
    return datetime.now(EASTERN)


def _connect(path: Path, write: bool):
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Give new journals private permissions regardless of the user's umask.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    connection = (
        sqlite3.connect(path) if write
        else sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if write:
        connection.executescript(SCHEMA)
    return connection


def _nonblank(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("must contain text")
    return value.strip()


def _ticker(value):
    value = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9./-]{0,19}", value):
        raise argparse.ArgumentTypeError("enter a ticker such as WDC or BRK.B")
    return value


def _iso_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use YYYY-MM-DD")


def _amount(value):
    if not re.fullmatch(r"[+-]?[0-9]{1,14}(?:\.[0-9]{1,8})?", value):
        raise argparse.ArgumentTypeError("enter an amount as a decimal, such as 25.00")
    return str(Decimal(value))


def _nonnegative(value):
    amount = _amount(value)
    if Decimal(amount) < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return amount


def _positive(value):
    amount = _amount(value)
    if Decimal(amount) <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return amount


def _record(connection, args, now):
    today = now.date().isoformat()
    decided_on = args.decided_on or today
    if decided_on > today:
        raise ValueError("Decision date cannot be in the future.")
    if args.review_on < decided_on:
        raise ValueError("Review date cannot precede the decision date.")
    retrospective = args.retrospective or decided_on < today
    with connection:
        cursor = connection.execute(
            """INSERT INTO decisions
               (recorded_at, decided_on, retrospective, symbol, action, thesis,
                invalidation, review_on, reference_price, size_usd, risk_usd)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (now.isoformat(), decided_on, retrospective, args.symbol, args.action,
             args.thesis, args.invalidation, args.review_on, args.reference_price,
             args.size_usd, args.risk_usd),
        )
    return {"decision_id": cursor.lastrowid, "retrospective": retrospective}


def _review(connection, args, now):
    decision = connection.execute(
        "SELECT decided_on FROM decisions WHERE id = ?", (args.id,)
    ).fetchone()
    if decision is None:
        raise ValueError(f"Decision {args.id} was not found.")
    today = now.date().isoformat()
    observed_on = args.observed_on or today
    if not decision["decided_on"] <= observed_on <= today:
        raise ValueError("Observation date must be between the decision date and today.")
    with connection:
        cursor = connection.execute(
            """INSERT INTO reviews
               (decision_id, recorded_at, observed_on, observed_price, realized_pnl, process, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (args.id, now.isoformat(), observed_on, args.observed_price, args.realized_pnl,
             args.process, args.notes),
        )
    return {"decision_id": args.id, "review_id": cursor.lastrowid}


def _price_move(reference, observed):
    if reference is None or observed is None:
        return None
    with localcontext() as context:
        context.prec = 48
        change = (Decimal(observed) / Decimal(reference) - 1) * 100
        return format(change, ".2f")


def _entries(connection, today, symbol=None):
    query = "SELECT * FROM decisions"
    params = ()
    if symbol is not None:
        query += " WHERE symbol = ?"
        params = (symbol,)
    decisions = {
        row["id"]: dict(row) for row in connection.execute(query + " ORDER BY decided_on, id", params)
    }
    for decision in decisions.values():
        decision["retrospective"] = bool(decision["retrospective"])
        decision["reviews"] = []
    for row in connection.execute("SELECT * FROM reviews ORDER BY id"):
        if row["decision_id"] not in decisions:
            continue
        decision = decisions[row["decision_id"]]
        review = dict(row)
        review["asset_price_move_pct"] = _price_move(
            decision["reference_price"], review["observed_price"]
        )
        decision["reviews"].append(review)
    for decision in decisions.values():
        if decision["reviews"]:
            decision["status"] = "reviewed"
        elif decision["review_on"] <= today:
            decision["status"] = "due"
        else:
            decision["status"] = "pending"
    return list(decisions.values())


def _scorecard(decisions, today):
    months = {}
    for decision in decisions:
        month = decision["decided_on"][:7]
        row = months.setdefault(month, {
            "decisions": 0,
            "retrospective": 0,
            "prospective": 0,
            "prospective_passes": 0,
            "prospective_with_risk_budget": 0,
            "due_prospective_reviews": 0,
            "due_prospective_reviews_completed": 0,
            "due_prospective_reviews_logged_by_deadline": 0,
            "prospective_process_assessments": dict.fromkeys(ASSESSMENTS, 0),
            "prospective_with_price_observation": 0,
            "prospective_with_reported_realized_pnl": 0,
        })
        row["decisions"] += 1
        if decision["retrospective"]:
            row["retrospective"] += 1
            continue
        row["prospective"] += 1
        row["prospective_passes"] += decision["action"] == "pass"
        row["prospective_with_risk_budget"] += decision["risk_usd"] is not None
        reviews = decision["reviews"]
        if decision["review_on"] <= today:
            row["due_prospective_reviews"] += 1
            if reviews:
                row["due_prospective_reviews_completed"] += 1
                first_logged_date = reviews[0]["recorded_at"][:10]
                row["due_prospective_reviews_logged_by_deadline"] += first_logged_date <= decision["review_on"]
        if reviews:
            latest_assessment = next((item["process"] for item in reversed(reviews) if item["process"]), None)
            if latest_assessment:
                row["prospective_process_assessments"][latest_assessment] += 1
            row["prospective_with_price_observation"] += any(
                item["asset_price_move_pct"] is not None for item in reviews
            )
            row["prospective_with_reported_realized_pnl"] += any(
                item["realized_pnl"] is not None for item in reviews
            )
    return {"as_of": today, "monthly_cohorts": months}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to the local SQLite journal.")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="Log the decision and its reasoning.")
    record.add_argument("symbol", type=_ticker)
    record.add_argument("action", choices=ACTIONS)
    record.add_argument("--thesis", required=True, type=_nonblank)
    record.add_argument("--invalidation", required=True, type=_nonblank)
    record.add_argument("--review-on", required=True, type=_iso_date)
    record.add_argument("--decided-on", type=_iso_date, help="Older dates are marked retrospective.")
    record.add_argument("--retrospective", action="store_true", help="Mark a decision written with hindsight.")
    record.add_argument("--reference-price", type=_positive)
    record.add_argument("--size-usd", type=_nonnegative)
    record.add_argument("--risk-usd", type=_nonnegative)
    review = commands.add_parser("review", help="Append an observation and assess how the plan was followed.")
    review.add_argument("id", type=int)
    review.add_argument("--notes", required=True, type=_nonblank)
    review.add_argument("--observed-on", type=_iso_date)
    review.add_argument("--observed-price", type=_nonnegative)
    review.add_argument("--realized-pnl", type=_amount, help="Actual, independently known dollar outcome.")
    review.add_argument("--process", choices=ASSESSMENTS)
    listing = commands.add_parser("list", help="List decisions and their review history.")
    listing.add_argument("--symbol", type=_ticker)
    listing.add_argument("--status", choices=("all", "pending", "due", "reviewed"), default="all")
    commands.add_parser("scorecard", help="Show process and review coverage by decision month.")
    args = parser.parse_args(argv)
    now = _now()
    today = now.date().isoformat()
    path = args.db.expanduser()
    try:
        if args.command in ("record", "review"):
            if args.command == "review" and not path.is_file():
                raise ValueError("No decisions have been recorded.")
            with closing(_connect(path, write=True)) as connection:
                result = _record(connection, args, now) if args.command == "record" else _review(connection, args, now)
        else:
            decisions = []
            if path.is_file():
                with closing(_connect(path, write=False)) as connection:
                    connection.execute("BEGIN")
                    decisions = _entries(connection, today, getattr(args, "symbol", None))
            if args.command == "scorecard":
                result = _scorecard(decisions, today)
            else:
                result = [
                    entry for entry in decisions if args.status == "all" or entry["status"] == args.status
                ]
    except (OSError, sqlite3.Error, ValueError, InvalidOperation) as exc:
        print(f"Decision journal: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
