"""Remember which public market events have already triggered notifications."""

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .data_paths import DATA_DIR


DEFAULT_DB_PATH = DATA_DIR / "monitor_state.sqlite3"


def seen(path: Path, key: str) -> bool:
    if not path.exists():
        return False
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        table_exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'notifications'"
        ).fetchone()
        return bool(table_exists and db.execute(
            "SELECT 1 FROM notifications WHERE key = ?", (key,)
        ).fetchone())


def mark(path: Path, keys: list[str]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS notifications (key TEXT PRIMARY KEY NOT NULL)")
        db.executemany("INSERT OR IGNORE INTO notifications (key) VALUES (?)", ((key,) for key in keys))


def event_key(value: str) -> str:
    if not value.strip() or any(char in value for char in "\r\n"):
        raise argparse.ArgumentTypeError("event keys must be nonempty, single-line strings")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("seen", help="Exit 0 if the event was recorded, 1 if unseen.")
    check.add_argument("key", type=event_key)
    save = commands.add_parser("mark", help="Record one or more event keys in a single transaction.")
    save.add_argument("keys", nargs="+", type=event_key)
    args = parser.parse_args(argv)
    try:
        if args.command == "seen":
            return 0 if seen(args.db, args.key) else 1
        mark(args.db, args.keys)
        return 0
    except (OSError, sqlite3.Error) as exc:
        print(f"Monitor state error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
