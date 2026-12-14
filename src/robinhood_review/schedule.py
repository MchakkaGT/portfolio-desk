"""Gate local scheduled workflows and report completed, skipped, or missed slots."""

import argparse
import json
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from time import sleep
from zoneinfo import ZoneInfo

from .data_paths import DATA_DIR

ROOT = Path(__file__).resolve().parents[2]
TASKS_PATH = ROOT / "deployment" / "desktop_tasks.json"
DEFAULT_DB = DATA_DIR / "desktop_schedule.sqlite3"
EASTERN = ZoneInfo("America/New_York")
EARLY_WINDOW = timedelta(minutes=5)
START_WINDOW = timedelta(minutes=45)
LEASE = timedelta(minutes=60)
SCHEMA = """
CREATE TABLE IF NOT EXISTS enabled (
    task TEXT PRIMARY KEY,
    armed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    task TEXT NOT NULL,
    slot TEXT NOT NULL,
    started_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    ended_at TEXT,
    result TEXT CHECK (result IN ('ok','failed')),
    PRIMARY KEY (task, slot)
);
"""


def _now():
    return datetime.now(timezone.utc)


def _iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def definitions():
    spec = json.loads(TASKS_PATH.read_text(encoding="utf-8"))
    if spec["version"] != 1 or spec["timezone"] != EASTERN.key:
        raise ValueError("Unsupported schedule definition.")
    return {task["key"]: task for task in spec["tasks"]}


def _expected(task, first, last):
    first_day, last_day = first.astimezone(EASTERN).date(), last.astimezone(EASTERN).date()
    day = first_day
    while day <= last_day:
        if day.weekday() in task["weekdays"]:
            for slot_time in task["times_eastern"]:
                slot = datetime.combine(day, time.fromisoformat(slot_time), EASTERN).astimezone(timezone.utc)
                if first <= slot <= last:
                    yield slot
        day += timedelta(days=1)


def _label(instant):
    return instant.astimezone(EASTERN).isoformat(timespec="minutes")


class Schedule:
    def __init__(self, path=DEFAULT_DB, *, clock=_now):
        self.path = Path(path)
        self.clock = clock
        self.tasks = definitions()

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def arm(self, task):
        now = _iso(self.clock())
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO enabled VALUES (?, ?)", (task, now))
        return {"task": task, "armed": True}

    def disarm(self, task):
        if self.path.is_file():
            with self._write() as db:
                db.execute("DELETE FROM enabled WHERE task = ?", (task,))
        return {"task": task, "armed": False}

    def claim(self, task, *, expected_slot=None):
        if not self.path.is_file():
            return {"decision": "disarmed"}
        now = self.clock()
        current = _iso(now)
        with self._write() as db:
            enabled = db.execute("SELECT armed_at FROM enabled WHERE task = ?", (task,)).fetchone()
            if not enabled:
                return {"decision": "disarmed"}
            start = max(datetime.fromisoformat(enabled["armed_at"]), now - START_WINDOW)
            slot = next(_expected(self.tasks[task], start, now), None)
            if slot is None or (expected_slot is not None and slot != expected_slot):
                return {"decision": "outside_slot"}
            slot_key = _iso(slot)
            if db.execute("SELECT 1 FROM runs WHERE task = ? AND slot = ?", (task, slot_key)).fetchone():
                return {"decision": "already_claimed", "slot_eastern": _label(slot)}
            if db.execute("SELECT 1 FROM runs WHERE ended_at IS NULL AND deadline > ?", (current,)).fetchone():
                return {"decision": "another_workflow_running", "slot_eastern": _label(slot)}
            deadline = min(now + LEASE, slot + LEASE)
            token = f"lease-{secrets.token_urlsafe(24)}"
            db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                       (task, slot_key, current, _iso(deadline), token))
        return {"decision": "run", "slot_eastern": _label(slot), "deadline_eastern": _label(deadline), "token": token}

    def claim_for_cli(self, task, *, wait=sleep):
        if not self.path.is_file():
            return {"decision": "disarmed"}
        now = self.clock()
        slot = min(_expected(self.tasks[task], now + datetime.resolution, now + EARLY_WINDOW), default=None)
        if slot is not None:
            with closing(self._read()) as db:
                enabled = db.execute("SELECT 1 FROM enabled WHERE task = ?", (task,)).fetchone()
            if not enabled:
                return {"decision": "disarmed"}
            remaining = (slot - self.clock()).total_seconds()
            if remaining > 0:
                wait(min(remaining, EARLY_WINDOW.total_seconds()))
        return self.claim(task, expected_slot=slot)

    def check(self, task, token):
        if not self.path.is_file():
            return {"decision": "stop"}
        with closing(self._read()) as db:
            row = db.execute(
                """SELECT 1 FROM runs JOIN enabled USING (task)
                   WHERE task = ? AND token = ? AND ended_at IS NULL AND deadline > ?
                     AND enabled.armed_at <= runs.started_at""", (task, token, _iso(self.clock())),
            ).fetchone()
        return {"decision": "run" if row else "stop"}

    def finish(self, task, token, result):
        if not self.path.is_file():
            raise ValueError("No active local schedule.")
        with self._write() as db:
            now = _iso(self.clock())
            count = db.execute("""UPDATE runs SET ended_at = ?, result = ?
                                  WHERE task = ? AND token = ? AND ended_at IS NULL AND deadline > ?""",
                               (now, result, task, token, now)).rowcount
        if not count:
            raise ValueError("Run already ended, expired, or does not exist.")
        return {"task": task, "result": result}

    def _read(self):
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def status(self, days=7):
        now = self.clock()
        cutoff = now - timedelta(days=days)
        current = _iso(now)
        if self.path.is_file():
            with closing(self._read()) as db:
                armed = {row["task"]: row["armed_at"] for row in db.execute("SELECT * FROM enabled")}
                history = {(row["task"], row["slot"]): row for row in db.execute(
                    "SELECT task,slot,deadline,result FROM runs WHERE slot >= ?", (_iso(cutoff),))}
        else:
            armed, history = {}, {}
        output = {}
        for key, spec in self.tasks.items():
            slots = {slot: row for (task, slot), row in history.items() if task == key}
            if key in armed:
                for when in _expected(spec, max(cutoff, datetime.fromisoformat(armed[key])), now):
                    slots.setdefault(_iso(when), None)
            runs = []
            for when, row in sorted(slots.items(), reverse=True):
                slot = datetime.fromisoformat(when)
                if row is None:
                    status = "missed" if now - slot >= START_WINDOW else "waiting"
                else:
                    status = row["result"] or ("running" if current < row["deadline"] else "incomplete")
                runs.append({"slot_eastern": _label(slot), "status": status})
            output[key] = {"armed": key in armed, "runs": runs}
        return output


def render(task, os_name, project):
    spec = definitions()[task]
    if os_name == "windows":
        runner = r"& .\.venv\Scripts\python.exe scripts/run_module.py"
    else:
        runner = ".venv/bin/python scripts/run_module.py"
    return spec["prompt"].replace("{{PROJECT_PATH}}", str(project)).replace("{{RUN_MODULE}}", runner)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="action", required=True)
    keys = tuple(definitions())
    for name in ("arm", "disarm", "claim", "check", "finish", "prompt"):
        command = commands.add_parser(name)
        command.add_argument("task", choices=keys)
        if name == "arm":
            command.add_argument("--confirm-primary", action="store_true", required=True)
        if name in {"check", "finish"}:
            command.add_argument("token")
        if name == "finish":
            command.add_argument("--result", choices=("ok", "failed"), required=True)
        if name == "prompt":
            command.add_argument("--os", choices=("windows", "macos"),
                                 default="windows" if os.name == "nt" else "macos")
    status = commands.add_parser("status")
    status.add_argument("--days", type=int, choices=range(1, 32), metavar="1..31", default=7)
    args = parser.parse_args(argv)
    if args.action == "prompt":
        print(render(args.task, args.os, ROOT))
        return 0
    try:
        guard = Schedule(args.db)
        if args.action == "status":
            payload = guard.status(args.days)
        elif args.action == "claim":
            payload = guard.claim_for_cli(args.task)
        elif args.action == "check":
            payload = guard.check(args.task, args.token)
        elif args.action == "finish":
            payload = guard.finish(args.task, args.token, args.result)
        else:
            payload = getattr(guard, args.action)(args.task)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Schedule guard: {exc}\n")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
