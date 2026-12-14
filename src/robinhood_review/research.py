"""Store source-linked news, earnings, digests, and research briefs locally."""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .data_paths import DATA_DIR


DEFAULT_RESEARCH_PATH = DATA_DIR / "research.sqlite3"
KINDS = ("article", "news", "earnings", "digest", "thesis")
SOURCE_ROLES = ("primary", "independent", "community")
SOURCE_STANCES = ("bullish", "bearish", "mixed", "neutral", "expectations")
DECISION_FIELDS = ("company_name", "business", "expectations", "upside", "downside", "takeaway")


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonempty text.")
    return value.strip()


def _date(value, field):
    value = _text(value, field)
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} must use YYYY-MM-DD.") from None
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must use YYYY-MM-DD.")
    return value


def _ticker(value):
    value = _text(value, "ticker").upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,14}", value, flags=re.ASCII):
        raise ValueError("ticker must be a single market symbol.")
    return value


def _kind(value):
    if value not in KINDS:
        raise ValueError(f"kind must be one of: {', '.join(KINDS)}.")
    return value


def _list(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a JSON array.")
    return value


def _source(item):
    if not isinstance(item, Mapping):
        raise ValueError("Each source needs a label and a URL.")
    label = _text(item.get("label"), "source label")
    url = _text(item.get("url"), "source URL")
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme == "https" and parsed.hostname and parsed.username is None
        valid = valid and not any(char.isspace() or ord(char) < 32 or char == "\\" for char in url)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Source URLs must be HTTPS links without credentials.")
    clean = {"label": label, "url": url}
    if item.get("role") is not None:
        if item["role"] not in SOURCE_ROLES:
            raise ValueError("Source role must be primary, independent, or community.")
        clean["role"] = item["role"]
    if item.get("finding") is not None:
        clean["finding"] = _text(item["finding"], "source finding")
    if item.get("stance") is not None:
        if item["stance"] not in SOURCE_STANCES:
            raise ValueError("Invalid source stance.")
        clean["stance"] = item["stance"]
    if item.get("published_on") is not None:
        clean["published_on"] = _date(item["published_on"], "source publication date")
    if item.get("horizon") is not None:
        clean["horizon"] = _text(item["horizon"], "source horizon")
    return clean


def dashboard_ready(brief):
    """Require a primary record and distinct independent analysis for public briefs."""
    if brief.get("kind") == "digest" and not brief.get("ticker"):
        return True
    primary, independent = set(), set()
    for source in brief.get("sources", []):
        if not source.get("finding"):
            continue
        host = urlsplit(source["url"]).hostname.removeprefix("www.")
        if source.get("role") == "primary":
            primary.add(host)
        elif source.get("role") == "independent":
            independent.add(host)
    return any(a != b and not a.endswith('.' + b) and not b.endswith('.' + a)
               for a in primary for b in independent)


def _normalize(brief):
    if not isinstance(brief, Mapping):
        raise ValueError("Expected one JSON research brief object.")
    clean = {
        "kind": _kind(brief.get("kind")),
        "title": _text(brief.get("title"), "title"),
        "ticker": _ticker(brief["ticker"]) if brief.get("ticker") is not None else None,
        "date": _date(brief.get("date"), "date"),
        "event_date": _date(brief["event_date"], "event_date") if brief.get("event_date") is not None else None,
        "summary": _text(brief.get("summary"), "summary"),
        "invalidation": _text(brief["invalidation"], "invalidation") if brief.get("invalidation") is not None else None,
        "sources": [_source(item) for item in _list(brief.get("sources", []), "sources")],
    }
    for field in ("evidence", "risks", "watch_next"):
        clean[field] = [_text(item, field) for item in _list(brief.get(field, []), field)]
    if brief.get("decision_context") is not None:
        context = brief["decision_context"]
        if not isinstance(context, Mapping):
            raise ValueError("decision_context must be a JSON object.")
        clean["decision_context"] = {field: _text(context.get(field), field) for field in DECISION_FIELDS}

    if brief.get("key") is not None:
        key = _text(brief["key"], "key")
        if len(key) > 500 or not key.isprintable():
            raise ValueError("key must use at most 500 printable characters on one line.")
        clean["key"] = key
    return clean


def _row(result):
    research_id, saved_at, data = result
    return {"id": research_id, "saved_at": saved_at, **json.loads(data)}


def save_research(brief, *, path=DEFAULT_RESEARCH_PATH):
    """Save a brief or update the brief with the same stable key."""
    data = _normalize(brief)
    key = ("explicit", data["key"]) if "key" in data else (
        "derived", data["kind"], data["ticker"], data["date"], data["title"]
    )
    identity = json.dumps(key, separators=(",", ":"))
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    saved_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS research (
                id INTEGER PRIMARY KEY,
                identity TEXT NOT NULL UNIQUE,
                saved_at TEXT NOT NULL,
                date TEXT NOT NULL,
                ticker TEXT,
                kind TEXT NOT NULL,
                data TEXT NOT NULL
            )
        """)
        db.execute("""
            INSERT INTO research (identity, saved_at, date, ticker, kind, data)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (identity) DO UPDATE SET
                saved_at = excluded.saved_at, date = excluded.date,
                ticker = excluded.ticker, kind = excluded.kind, data = excluded.data
            WHERE research.data != excluded.data
              AND (json_type(research.data, '$.decision_context') IS NULL
                   OR json_type(excluded.data, '$.decision_context') IS NOT NULL)
        """, (identity, saved_at, data["date"], data["ticker"], data["kind"], payload))
        return _row(db.execute(
            "SELECT id, saved_at, data FROM research WHERE identity = ?", (identity,)
        ).fetchone())


def list_research(*, path=DEFAULT_RESEARCH_PATH, ticker=None, kind=None):
    """Return briefs ordered by newest as-of date first."""
    path = Path(path).resolve()
    if not path.exists():
        return []
    conditions, values = [], []
    if ticker is not None:
        conditions.append("ticker = ?")
        values.append(_ticker(ticker))
    if kind is not None:
        conditions.append("kind = ?")
        values.append(_kind(kind))
    query = "SELECT id, saved_at, data FROM research"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY date DESC, saved_at DESC, id DESC"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        initialized = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'research'"
        ).fetchone()
        return [_row(result) for result in db.execute(query, values)] if initialized else []


def list_research_preferences(*, path=DEFAULT_RESEARCH_PATH):
    """Read visibility and stars separately from the saved research and its event key."""
    path = Path(path).resolve()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'research_preferences'").fetchone():
            return {}
        return {str(research_id): {"starred": bool(starred), "dismissed": bool(dismissed)}
                for research_id, starred, dismissed in db.execute(
                    "SELECT research_id, starred, dismissed FROM research_preferences WHERE starred OR dismissed"
                )}


def set_research_preference(research_id, field, value, *, path=DEFAULT_RESEARCH_PATH):
    if type(research_id) is not int or not 0 < research_id < 2**63:
        raise ValueError("Select a saved research brief.")
    if field not in ("starred", "dismissed") or type(value) is not bool:
        raise ValueError("Set either the star or dismissal to true or false.")
    path = Path(path).resolve()
    if not path.is_file():
        raise ValueError("This research brief is unavailable.")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'research'").fetchone()
        if not exists or not db.execute("SELECT 1 FROM research WHERE id = ?", (research_id,)).fetchone():
            raise ValueError("This research brief is unavailable.")
        db.execute("""
            CREATE TABLE IF NOT EXISTS research_preferences (
                research_id INTEGER PRIMARY KEY REFERENCES research(id) ON DELETE CASCADE,
                starred INTEGER NOT NULL DEFAULT 0 CHECK (starred IN (0, 1)),
                dismissed INTEGER NOT NULL DEFAULT 0 CHECK (dismissed IN (0, 1))
            )
        """)
        db.execute(f"""
            INSERT INTO research_preferences (research_id, {field}) VALUES (?, ?)
            ON CONFLICT (research_id) DO UPDATE SET {field} = excluded.{field}
        """, (research_id, value))
        starred, dismissed = db.execute(
            "SELECT starred, dismissed FROM research_preferences WHERE research_id = ?", (research_id,)
        ).fetchone()
        return {"id": research_id, "starred": bool(starred), "dismissed": bool(dismissed)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_RESEARCH_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("add", help="Save one research brief as JSON from stdin.")
    listing = commands.add_parser("list", help="List saved research briefs as JSON.")
    listing.add_argument("--ticker")
    listing.add_argument("--kind", choices=KINDS)
    args = parser.parse_args(argv)
    try:
        if args.command == "add":
            result = save_research(json.load(sys.stdin), path=args.db.expanduser())
        else:
            result = list_research(path=args.db.expanduser(), ticker=args.ticker, kind=args.kind)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Research board: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
