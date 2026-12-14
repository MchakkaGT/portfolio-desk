"""Durable, per-workflow scheduling and fenced worker attempts."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from . import market_sessions
from .market_sessions import EASTERN, in_regular_session, regular_close
from .schedule import _expected, _iso, _label, definitions


TIMEOUT = {"paper": 540, "news": 720, "earnings": 720, "weekly": 720, "paper_check": 540,
           "paper_entry_check": 240, "paper_probe": 90, "paper_event": 540, "overnight_checkpoint": 90,
           "paper_compare": 600}
PAPER_LANE = frozenset({"paper", "paper_check", "paper_entry_check", "paper_event"})
START_WINDOW = timedelta(minutes=45)
MAX_ATTEMPTS = 3
PROBE_WINDOW = timedelta(minutes=2)
PROBE_START_GRACE = timedelta(seconds=15)
EVENT_WINDOW = timedelta(minutes=10)
EVENT_MAX_AGE = timedelta(minutes=10)
EVENT_MIN_TIME_TO_CLOSE = timedelta(minutes=10)
EVENT_COOLDOWN = timedelta(minutes=30)
EVENT_DAILY_LIMIT = 4
INTRADAY_NAMES = {"paper_probe": "Paper Lab intraday monitor", "paper_event": "Paper Lab event research"}
CHECKPOINT = {"name": "Paper Lab 1 a.m. checkpoint", "times_eastern": ["01:00"], "weekdays": range(7)}
ANALYSIS_WORKFLOWS = frozenset({"paper", "paper_check", "paper_event", "news", "earnings"})
RESEARCH_LIMITS = {"total": 6, "optional": 2, "window_seconds": 18000}
DEFERRED_TTL = timedelta(hours=24)
DEFERRED_LIMIT = 32
TICKER = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,14}", re.ASCII)
TRIGGER_REASON = re.compile(r"[a-z][a-z0-9_.:-]{0,63}", re.ASCII)
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL, scheduled TEXT NOT NULL,
    expires TEXT NOT NULL, state TEXT NOT NULL, ready TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0, started TEXT, ended TEXT,
    lease TEXT, lease_until TEXT, error TEXT, output TEXT,
    UNIQUE(workflow, scheduled)
);
CREATE INDEX IF NOT EXISTS runnable_jobs ON jobs(state, ready, scheduled);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_workflow ON jobs(workflow)
    WHERE state IN ('starting','running');
CREATE TABLE IF NOT EXISTS job_log (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL REFERENCES jobs(id),
    at TEXT NOT NULL, attempt INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT
);
CREATE TABLE IF NOT EXISTS scheduler (id INTEGER PRIMARY KEY CHECK(id=1), cursor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scheduler_heartbeat (id INTEGER PRIMARY KEY CHECK(id=1), seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scheduler_intraday (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scheduler_extended (id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS api_rate (name TEXT PRIMARY KEY, next_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS paper_event_triggers (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    ticker TEXT NOT NULL,
    session_date TEXT NOT NULL,
    reason TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    evidence TEXT NOT NULL,
    UNIQUE(ticker, session_date, reason)
);
CREATE INDEX IF NOT EXISTS paper_event_session ON paper_event_triggers(session_date);
CREATE TRIGGER IF NOT EXISTS paper_event_no_update BEFORE UPDATE ON paper_event_triggers
    BEGIN SELECT RAISE(ABORT, 'event triggers are immutable'); END;
CREATE TRIGGER IF NOT EXISTS paper_event_no_delete BEFORE DELETE ON paper_event_triggers
    BEGIN SELECT RAISE(ABORT, 'event triggers are immutable'); END;
CREATE TRIGGER IF NOT EXISTS paper_event_no_replace BEFORE INSERT ON paper_event_triggers
    WHEN EXISTS (SELECT 1 FROM paper_event_triggers WHERE job_id=NEW.job_id OR
        (ticker=NEW.ticker AND session_date=NEW.session_date AND reason=NEW.reason))
    BEGIN SELECT RAISE(ABORT, 'event triggers are immutable'); END;
CREATE TABLE IF NOT EXISTS paper_event_budget (
    id INTEGER PRIMARY KEY CHECK(id=1), deferred_until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS research_reservations (
    job_id TEXT NOT NULL REFERENCES jobs(id), attempt INTEGER NOT NULL,
    reserved_at TEXT NOT NULL, optional INTEGER NOT NULL,
    PRIMARY KEY(job_id, attempt)
);
CREATE INDEX IF NOT EXISTS research_reservation_time ON research_reservations(reserved_at);
CREATE TABLE IF NOT EXISTS comparison_jobs (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), case_id TEXT NOT NULL UNIQUE, market_date TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS comparison_start_reservations (
    job_id TEXT NOT NULL REFERENCES jobs(id), arm TEXT NOT NULL CHECK(arm IN ('baseline','enhanced')),
    reserved_at TEXT NOT NULL, PRIMARY KEY(job_id,arm)
);
CREATE TABLE IF NOT EXISTS deferred_signals (
    ticker TEXT NOT NULL, session_date TEXT NOT NULL, source_job_id TEXT NOT NULL REFERENCES jobs(id),
    observed_at TEXT NOT NULL, trigger_reason TEXT NOT NULL, evidence TEXT NOT NULL,
    deferred_for TEXT NOT NULL, deferred_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    resolved_at TEXT, resolved_job_id TEXT REFERENCES jobs(id),
    PRIMARY KEY(ticker, session_date)
);
CREATE INDEX IF NOT EXISTS deferred_signal_expiry ON deferred_signals(expires_at) WHERE resolved_at IS NULL;
"""


def now_utc():
    return datetime.now(timezone.utc)


def _session_close(now):
    day = now.astimezone(EASTERN).date()
    close = regular_close(day)
    return datetime.combine(day, close, EASTERN) if close else None


def _probe_slot(now, *, extended=False):
    local = now.astimezone(EASTERN)
    if extended and not in_regular_session(local):
        window = market_sessions.market_window(now)
        if window is None:
            return None
        interval = timedelta(minutes=10)
        due = window.start + ((now - window.start) // interval) * interval
        # Robinhood changes the overnight wire tag to premarket at 04:00. The
        # new provider phase has no completed bars on that exact boundary.
        if (due > window.start and due.astimezone(EASTERN).time() != time(4)
                and window.end - due >= PROBE_WINDOW and now - due < PROBE_START_GRACE):
            return due
        return None
    close = _session_close(local)
    if close is None or local.time() < time(9, 35) or local >= close:
        return None
    due = local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0)
    if close - due >= PROBE_WINDOW and local - due < PROBE_START_GRACE:
        return due
    return None


def _checkpoints(first, last):
    for due in _expected(CHECKPOINT, first, last):
        if (window := market_sessions.market_window(due)) is not None and window.name == "overnight":
            yield due


def _limits(values):
    if values is not None and (not isinstance(values, dict) or values.keys() - RESEARCH_LIMITS.keys()):
        raise ValueError("Research limits accept total, optional and window_seconds.")
    limits = {**RESEARCH_LIMITS, **(values or {})}
    if (any(type(value) is not int for value in limits.values()) or limits["total"] < 1
            or not 0 <= limits["optional"] <= limits["total"] or not 1 <= limits["window_seconds"] <= 604800):
        raise ValueError("Research limits need positive total and window, and optional no greater than total.")
    return limits


def _trigger_parts(trigger):
    if not isinstance(trigger, dict):
        raise ValueError("An intraday trigger must be an object.")
    ticker, reason, observed = (trigger.get(field) for field in ("ticker", "reason", "observed_at"))
    if not isinstance(ticker, str) or not TICKER.fullmatch(ticker):
        raise ValueError("An intraday trigger needs a public ticker.")
    if not isinstance(reason, str) or not TRIGGER_REASON.fullmatch(reason):
        raise ValueError("An intraday trigger needs a stable reason code.")
    if isinstance(observed, str):
        observed = datetime.fromisoformat(observed)
    if not isinstance(observed, datetime) or observed.utcoffset() is None:
        raise ValueError("An intraday trigger needs a zoned observation timestamp.")
    evidence = trigger.get("evidence", {})
    if not isinstance(evidence, dict):
        raise ValueError("Intraday trigger evidence must be a public JSON object.")
    return ticker, reason, observed.astimezone(timezone.utc), evidence


def _trigger_json(evidence):
    payload = json.dumps(evidence, separators=(",", ":"), allow_nan=False)
    if len(payload.encode("utf-8")) > 8192:
        raise ValueError("Intraday trigger evidence exceeds 8 KB.")
    return payload


def workflow_definitions():
    specs = definitions()
    if "news" in specs:
        specs["earnings"] = {**specs["news"], "name": "Robinhood earnings research"}
        specs["news"] = {**specs["news"], "name": "Robinhood material news"}
    return specs


def _workflow_slots(workflow, spec, first, last):
    """Keep fixed Paper Lab runs inside verified regular exchange sessions."""
    return (due for due in _expected(spec, first, last)
            if workflow != "paper" or in_regular_session(due))


class JobQueue:
    def __init__(self, path, *, clock=now_utc, research_limits=None):
        self.path = Path(path)
        self.clock = clock
        self.research_limits = _limits(research_limits)

    def initialize(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def _write(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _log(self, db, job_id, attempt, state, detail=None):
        db.execute("INSERT INTO job_log(id,at,attempt,state,detail) VALUES (?,?,?,?,?)",
                   (job_id, _iso(self.clock()), attempt, state, detail))

    def _enqueue(self, db, workflow, due, *, expires=None):
        slot = _iso(due)
        prefix = workflow.replace("_", "-") if workflow in INTRADAY_NAMES else workflow
        job_id = f"{prefix}-{due.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"
        if db.execute("""INSERT INTO jobs(id,workflow,scheduled,expires,state,ready)
                         VALUES (?,?,?,?,?,?) ON CONFLICT(workflow,scheduled) DO NOTHING""",
                      (job_id, workflow, slot, _iso(expires or due + START_WINDOW), "scheduled", slot)).rowcount:
            self._log(db, job_id, 0, "scheduled")
        return job_id

    def enqueue_check(self, due, *, overlap=False, live_entry=False):
        if due <= self.clock() or due.microsecond:
            raise ValueError("Schedule the diagnostic at a future time with whole-second precision.")
        if live_entry and overlap:
            raise ValueError("A live entry check uses only its isolated test ledger.")
        with self._write() as db:
            job_id = self._enqueue(db, "paper_entry_check" if live_entry else "paper_check", due)
            if overlap:
                for workflow in ("earnings", "news", "weekly"):
                    self._enqueue(db, workflow, due)
            return job_id

    def offer_event(self, job, trigger, *, extended=False, cooldown_minutes=30, limits=None):
        """Attach one recent public signal to a durable event job under a probe lease."""
        ticker, reason, observed, evidence = _trigger_parts(trigger)
        encoded = _trigger_json({**evidence, "source_probe_id": job["id"]})
        if type(cooldown_minutes) is not int or not 30 <= cooldown_minutes <= 240:
            raise ValueError("Event research cooldown must be 30 to 240 minutes.")
        settings = self.research_limits if limits is None else _limits(limits)

        with self._write() as db:
            row = self._owned(db, job)
            if not row or row["workflow"] != "paper_probe" or row["state"] != "running":
                raise LostLease("Only a running intraday probe can offer a trigger.")
            now = self.clock()
            window = self._event_window(now, extended and self._extended_enabled(db))
            if window is None:
                return {"status": "outside_session", "job_id": None}
            if not self._recent_observation(observed, now, window):
                return {"status": "stale", "job_id": None}
            session = window.trading_day.isoformat()
            close = window.end
            previous = db.execute("SELECT job_id,json_extract(evidence,'$.source_probe_id') FROM paper_event_triggers "
                                  "WHERE ticker=? AND session_date=? AND reason=?",
                                  (ticker, session, reason)).fetchone()
            if previous:
                return {"status": "duplicate", "job_id": previous[0], "same_probe": previous[1] == job["id"]}
            if close - now < EVENT_MIN_TIME_TO_CLOSE:
                return {"status": "too_late", "job_id": None}
            budget = self._analysis_budget(db, now, settings, optional=True)
            if not budget["allowed"]:
                return {key: value for key, value in {**budget, "job_id": None}.items() if key != "allowed"}
            pending = self._pending_event(db, now)
            if pending:
                return {"status": "pending", "job_id": pending}
            count = db.execute("SELECT COUNT(*) FROM paper_event_triggers WHERE session_date=?", (session,)).fetchone()[0]
            if count >= EVENT_DAILY_LIMIT:
                return {"status": "daily_limit", "job_id": None}
            if self._event_cooldown(db, now, minutes=cooldown_minutes):
                return {"status": "cooldown", "job_id": None}
            execution_id = self._enqueue(db, "paper_event", now.replace(microsecond=0), expires=min(now + EVENT_WINDOW, close))
            db.execute("INSERT INTO paper_event_triggers VALUES(?,?,?,?,?,?)",
                       (execution_id, ticker, session, reason, _iso(observed), encoded))
            if self._owned(db, job) is None:
                raise LostLease("The intraday probe lost its lease before publishing the trigger.")
            return {"status": "queued", "job_id": execution_id}

    @staticmethod
    def _event_window(now, extended):
        return market_sessions.market_window(now) if extended or in_regular_session(now) else None

    @staticmethod
    def _recent_observation(observed, now, window):
        return timedelta(0) <= now - observed <= EVENT_MAX_AGE and window.start <= observed < window.end

    @staticmethod
    def _extended_enabled(db):
        row = db.execute("SELECT enabled FROM scheduler_extended WHERE id=1").fetchone()
        return bool(row and row[0])

    @staticmethod
    def _pending_event(db, now):
        row = db.execute("""SELECT id FROM jobs WHERE workflow='paper_event' AND expires>? AND
                         state IN ('scheduled','retry_pending','starting','running') LIMIT 1""", (_iso(now),)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _last_event_start(db, *, except_id=None):
        start = db.execute("SELECT MAX(started) FROM jobs WHERE workflow='paper_event' AND id IS NOT ?",
                           (except_id,)).fetchone()[0]
        return datetime.fromisoformat(start) if start else None

    def _event_cooldown(self, db, now, *, except_id=None, minutes=None):
        start = self._last_event_start(db, except_id=except_id)
        cooldown = EVENT_COOLDOWN if minutes is None else timedelta(minutes=minutes)
        return start is not None and now < start + cooldown

    @staticmethod
    def _event_backoff(db, now):
        row = db.execute("SELECT deferred_until FROM paper_event_budget WHERE id=1").fetchone()
        return row[0] if row and row[0] > _iso(now) else None

    def event_for(self, job):
        """Read an event's original evidence by its durable execution identity."""
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT ticker,session_date,reason,observed_at,evidence FROM paper_event_triggers WHERE job_id=?",
                             (job["id"],)).fetchone()
            if row is None:
                return None
            evidence = json.loads(row["evidence"])
            evidence.pop("source_probe_id", None)
            return {**dict(row), "evidence": evidence}

    def defer_event_research(self, job, *, seconds=3600):
        """Persist a shared model backoff after a classified provider usage limit."""
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValueError("Event backoff must be between one second and one day.")
        with self._write() as db:
            row = self._owned(db, job)
            if row is None or row["state"] != "running" or row["workflow"] not in ANALYSIS_WORKFLOWS | {"paper_compare"}:
                raise LostLease("Only an active research workflow can defer analysis.")
            now = self.clock()
            until = _iso(now + timedelta(seconds=seconds))
            db.execute("""INSERT INTO paper_event_budget VALUES(1,?) ON CONFLICT(id) DO UPDATE SET
                        deferred_until=MAX(deferred_until, excluded.deferred_until)""", (until,))
            until = db.execute("SELECT deferred_until FROM paper_event_budget WHERE id=1").fetchone()[0]
            pending = db.execute("""SELECT t.job_id,t.ticker,t.reason,t.observed_at,t.evidence FROM paper_event_triggers t
                                  JOIN jobs j ON j.id=t.job_id WHERE j.state IN ('scheduled','retry_pending')
                                  AND j.expires>? AND (j.expires<=? OR t.observed_at<?)""",
                                 (_iso(now), until, _iso(datetime.fromisoformat(until) - EVENT_MAX_AGE))).fetchall()
            for event in pending:
                evidence = json.loads(event["evidence"])
                evidence.pop("source_probe_id", None)
                self._store_deferred(db, event["job_id"], {**dict(event), "evidence": evidence}, "usage_backoff", now)
            if self._owned(db, job) is None:
                raise LostLease("The job lost its lease before deferring analysis.")
            return until

    @staticmethod
    def _scheduled_analysis(db, now, window):
        """Protect unspent fixed slots, including ones still awaiting a worker."""
        latest = now + window
        upcoming = {}
        for workflow, spec in workflow_definitions().items():
            if workflow not in ANALYSIS_WORKFLOWS:
                continue
            for due in _workflow_slots(workflow, spec, now, latest):
                execution_id = f"{workflow}-{due:%Y%m%dT%H%M%SZ}"
                upcoming[execution_id] = {"workflow": workflow, "due_at": _iso(due)}
        # An actual reservation already consumes the rolling budget. Do not
        # protect the same execution a second time after restart or overlap.
        rows = db.execute("""SELECT j.id,j.workflow,j.scheduled,j.state,
                            EXISTS(SELECT 1 FROM research_reservations r WHERE r.job_id=j.id) AS reserved
                            FROM jobs j WHERE j.workflow IN ('paper','news','earnings')
                            AND j.scheduled<=? AND j.expires>?""", (_iso(latest), _iso(now))).fetchall()
        for row in rows:
            if row["reserved"] or row["state"] not in {"scheduled", "retry_pending", "starting", "running"}:
                upcoming.pop(row["id"], None)
            else:
                upcoming[row["id"]] = {"workflow": row["workflow"], "due_at": row["scheduled"]}
        return sorted(upcoming.values(), key=lambda item: (item["due_at"], item["workflow"]))

    @staticmethod
    def _analysis_reservations(db, after):
        rows = list(db.execute("SELECT reserved_at,optional FROM research_reservations WHERE reserved_at>?", (_iso(after),)))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='comparison_start_reservations'").fetchone():
            rows.extend(db.execute("SELECT reserved_at,1 AS optional FROM comparison_start_reservations WHERE reserved_at>?",
                                   (_iso(after),)))
        return sorted(rows, key=lambda row: row[0])

    def _analysis_budget(self, db, now, limits, *, optional, starts=1):
        if until := self._event_backoff(db, now):
            return {"status": "usage_backoff", "allowed": False, "retry_at": until}
        window = timedelta(seconds=limits["window_seconds"])
        rows = self._analysis_reservations(db, now - window)
        total = limits["total"]
        allowed = limits["optional"]
        optional_times = [row[0] for row in rows if row[1]] if optional else []
        if starts > total or optional and starts > allowed:
            return {"status": "optional_budget", "allowed": False, "retry_at": None}
        waits = []
        if len(rows) + starts > total:
            waits.append((rows[len(rows) + starts - total - 1][0], "local_budget"))
        if optional and len(optional_times) + starts > allowed:
            waits.append((optional_times[len(optional_times) + starts - allowed - 1], "optional_budget"))
        if waits:
            stamp, status = max(waits)
            retry_at = _iso(datetime.fromisoformat(stamp) + window)
            return {"status": status, "allowed": False, "retry_at": retry_at}
        if optional:
            scheduled = self._scheduled_analysis(db, now, window)
            projected = [datetime.fromisoformat(row[0]) for row in rows] + [now] * starts
            for item in scheduled:
                due = max(now, datetime.fromisoformat(item["due_at"]))
                # Project actual rolling capacity at each fixed slot. Counting
                # only the next 30 minutes starves the 1:30 paper run; counting
                # all future slots at once ignores reservations aging out.
                projected = [stamp for stamp in projected if stamp > due - window]
                projected.append(due)
                if len(projected) > total:
                    changes = [stamp + window for stamp in projected if stamp + window > now]
                    changes.extend(datetime.fromisoformat(row["due_at"]) + timedelta(minutes=1)
                                   for row in scheduled if datetime.fromisoformat(row["due_at"]) >= now)
                    return {"status": "scheduled_priority", "allowed": False, "retry_at": _iso(min(changes)),
                            "scheduled_jobs": scheduled, "constrained_at": _iso(due)}
        return {"status": "available", "allowed": True, "retry_at": None}

    def offer_comparison(self, source_job, case_id, observed_at):
        """Admit one fresh, public frozen case per Eastern date, without spending AI yet."""
        if not isinstance(case_id, str) or not re.fullmatch(r"case-[a-f0-9]{64}", case_id):
            raise ValueError("A comparison needs an immutable case hash.")
        with self._write() as db:
            owner = self._owned(db, source_job)
            if owner is None or owner["state"] != "running" or owner["workflow"] not in {"paper", "paper_event"}:
                raise LostLease("Only live Paper Lab research can offer a paired comparison.")
            if owner["workflow"] == "paper_event":
                # The source event still needs its own optional model start.
                # A two-start experiment must never race it for optional=2.
                return {"status": "source_event_priority", "allowed": False}
            now = self.clock()
            if not timedelta(0) <= now - observed_at < timedelta(minutes=15):
                return {"status": "case_expired", "allowed": False}
            day = observed_at.astimezone(EASTERN).date().isoformat()
            if db.execute("SELECT 1 FROM comparison_jobs WHERE market_date=?", (day,)).fetchone():
                return {"status": "daily_pair_limit", "allowed": False}
            receipt = self._analysis_budget(db, now, self.research_limits, optional=True, starts=2)
            if not receipt["allowed"]:
                return receipt
            if pending := self._unreserved_live_event(db, now):
                return {"status": "live_event_priority", "allowed": False, "live_job_id": pending}
            job_id = self._enqueue(db, "paper_compare", now, expires=observed_at + timedelta(minutes=15))
            db.execute("INSERT INTO comparison_jobs VALUES(?,?,?)", (job_id, case_id, day))
            return {"status": "queued", "allowed": True, "job_id": job_id}

    def comparison_for(self, job):
        self.check(job)
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT case_id FROM comparison_jobs WHERE job_id=?", (job["id"],)).fetchone()
            return row[0] if row else None

    def _unreserved_live_event(self, db, now):
        """Preserve a waiting/running live event's first optional start."""
        window = self._event_window(now, self._extended_enabled(db))
        if window is None or window.end - now < EVENT_MIN_TIME_TO_CLOSE:
            return None
        rows = db.execute("""SELECT j.id,t.observed_at FROM jobs j
            JOIN paper_event_triggers t ON t.job_id=j.id
            WHERE j.workflow='paper_event' AND j.expires>?
            AND j.state IN ('scheduled','retry_pending','starting','running')
            AND NOT EXISTS(SELECT 1 FROM research_reservations r WHERE r.job_id=j.id)
            ORDER BY j.scheduled""", (_iso(now),))
        for row in rows:
            if (self._recent_observation(datetime.fromisoformat(row["observed_at"]), now, window)
                    and not self._event_cooldown(db, now, except_id=row["id"])):
                return row["id"]
        return None

    def reserve_comparison(self, job):
        """Atomically reserve BOTH starts. A crashed or partly spent pair cannot be replayed."""
        with self._write() as db:
            owner = self._owned(db, job)
            if owner is None or owner["state"] != "running" or owner["workflow"] != "paper_compare":
                raise LostLease("Only the owned comparison worker can reserve a pair.")
            if db.execute("SELECT 1 FROM comparison_start_reservations WHERE job_id=?", (job["id"],)).fetchone():
                return {"status": "pair_already_reserved", "allowed": False}
            now = self.clock()
            if pending := self._unreserved_live_event(db, now):
                return {"status": "live_event_priority", "allowed": False, "live_job_id": pending}
            receipt = self._analysis_budget(db, now, self.research_limits, optional=True, starts=2)
            if receipt["allowed"]:
                db.executemany("INSERT INTO comparison_start_reservations VALUES(?,?,?)",
                               [(job["id"], arm, _iso(now)) for arm in ("baseline", "enhanced")])
                receipt["status"] = "reserved"
                receipt["reserved_starts"] = 2
            return receipt

    def reserve_analysis(self, job, *, limits=None):
        """Reserve at most one actual model launch per attempt, and one per event."""
        settings = self.research_limits if limits is None else _limits(limits)
        with self._write() as db:
            row = self._owned(db, job)
            if row is None or row["state"] != "running" or row["workflow"] not in ANALYSIS_WORKFLOWS:
                raise LostLease("Only an active research workflow can reserve analysis.")
            optional = row["workflow"] == "paper_event"
            prior = db.execute("SELECT MAX(attempt) FROM research_reservations WHERE job_id=?", (row["id"],)).fetchone()[0]
            if prior == row["attempt"] or (optional and prior is not None):
                return {"status": "already_reserved" if prior == row["attempt"] else "event_already_spent",
                        "allowed": False, "retry_at": None}
            now = self.clock()
            status = self._analysis_budget(db, now, settings, optional=optional)
            if status["allowed"]:
                db.execute("INSERT INTO research_reservations VALUES(?,?,?,?)",
                           (row["id"], row["attempt"], _iso(now), int(optional)))
                if self._owned(db, job) is None:
                    raise LostLease("The job lost its lease before reserving analysis.")
                status["status"] = "reserved"
            return status

    def defer_signal(self, job, trigger, reason):
        """Retain a public trigger for later review. It cannot create an event job."""
        if not isinstance(reason, str) or not TRIGGER_REASON.fullmatch(reason):
            raise ValueError("A deferred signal needs a stable deferral reason.")
        with self._write() as db:
            row = self._owned(db, job)
            if row is None or row["state"] != "running" or row["workflow"] not in {"paper_probe", "paper_event", "paper"}:
                raise LostLease("Only a running Paper Lab workflow can defer a signal.")
            receipt = self._store_deferred(db, row["id"], trigger, reason, self.clock())
            if self._owned(db, job) is None:
                raise LostLease("The job lost its lease before deferring a signal.")
            return receipt

    @staticmethod
    def _store_deferred(db, source_job_id, trigger, reason, now):
        ticker, trigger_reason, observed, evidence = _trigger_parts(trigger)
        encoded = _trigger_json(evidence)
        window = market_sessions.market_window(observed)
        if window is None or not timedelta(0) <= now - observed < DEFERRED_TTL:
            return {"status": "expired", "ticker": ticker, "expires_at": None}
        day = window.trading_day.isoformat()
        prior = db.execute("SELECT expires_at FROM deferred_signals WHERE ticker=? AND session_date=?",
                           (ticker, day)).fetchone()
        if prior:
            return {"status": "duplicate", "ticker": ticker, "expires_at": prior[0]}
        used = db.execute("SELECT COUNT(*) FROM deferred_signals WHERE session_date=?", (day,)).fetchone()[0]
        if used >= DEFERRED_LIMIT:
            return {"status": "full", "ticker": ticker, "expires_at": None}
        expires = _iso(observed + DEFERRED_TTL)
        db.execute("""INSERT INTO deferred_signals(ticker,session_date,source_job_id,observed_at,trigger_reason,
                    evidence,deferred_for,deferred_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                   (ticker, day, source_job_id, _iso(observed), trigger_reason, encoded, reason, _iso(now), expires))
        return {"status": "deferred", "ticker": ticker, "expires_at": expires}

    def deferred_signals(self, now=None):
        """List unresolved public signals within their review window, oldest first."""
        if not self.path.is_file():
            return []
        current = _iso(now if now is not None else self.clock())
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deferred_signals'").fetchone():
                return []
            rows = db.execute("""SELECT ticker,session_date,observed_at,trigger_reason AS reason,evidence,deferred_for,
                              deferred_at,expires_at FROM deferred_signals WHERE expires_at>? AND deferred_at<=?
                              AND (resolved_at IS NULL OR resolved_at>?) ORDER BY observed_at,ticker""",
                              (current, current, current))
            return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]

    def resolve_deferred(self, job, tickers, *, known_at=None):
        """Resolve active signals known when research inputs were collected."""
        symbols = list(dict.fromkeys([tickers] if isinstance(tickers, str) else tickers))
        if len(symbols) > 150 or any(not isinstance(ticker, str) or not TICKER.fullmatch(ticker) for ticker in symbols):
            raise ValueError("Deferred review needs up to 150 public tickers.")
        if not symbols:
            return 0
        with self._write() as db:
            row = self._owned(db, job)
            if row is None or row["state"] != "running" or row["workflow"] not in {"paper", "paper_event"}:
                raise LostLease("Only a running Paper Lab research job can resolve signals.")
            current = _iso(self.clock())
            cutoff = min(current, _iso(known_at)) if known_at is not None else current
            placeholders = ",".join("?" for _ in symbols)
            count = db.execute(f"""UPDATE deferred_signals SET resolved_at=?,resolved_job_id=?
                               WHERE ticker IN ({placeholders}) AND expires_at>? AND deferred_at<=? AND resolved_at IS NULL""",
                               (current, row["id"], *symbols, current, cutoff)).rowcount
            if self._owned(db, job) is None:
                raise LostLease("The job lost its lease before resolving deferred signals.")
            return count

    def retry_failed(self, job_id):
        """Requeue a repaired failure before expiry, preserving its original execution ID."""
        now = _iso(self.clock())
        with self._write() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND state='failed' AND expires>? AND attempt<?",
                             (job_id, now, MAX_ATTEMPTS)).fetchone()
            if not row:
                raise ValueError("The failed job is missing, expired, or out of attempts.")
            if row["workflow"] == "paper_compare":
                raise ValueError("A paired research attempt cannot be retried; capture a new forward case instead.")
            db.execute("UPDATE jobs SET state='retry_pending',ready=? WHERE id=?", (now, job_id))
            self._log(db, job_id, row["attempt"], "retry_pending", "Retry requested after repairing the failure.")

    def tick(self, *, recurring, intraday=False, extended=False):
        now = self.clock()
        current = _iso(now)
        with self._write() as db:
            cursor = db.execute("SELECT cursor FROM scheduler WHERE id=1").fetchone()
            if recurring:
                first = max(now - timedelta(days=14), datetime.fromisoformat(cursor[0])) if cursor else now - timedelta(seconds=3)
                if first <= now:
                    for workflow, spec in workflow_definitions().items():
                        for due in _workflow_slots(workflow, spec, first, now):
                            self._enqueue(db, workflow, due)
                    if extended:
                        start = first if self._extended_enabled(db) else now - START_WINDOW
                        for due in _checkpoints(start, now):
                            self._enqueue(db, "overnight_checkpoint", due)
            if recurring and (cursor is None or current > cursor[0]):
                db.execute("INSERT OR REPLACE INTO scheduler VALUES (1,?)", (current,))
            if recurring:
                db.execute("INSERT OR REPLACE INTO scheduler_heartbeat VALUES (1,?)", (current,))
                db.execute("""INSERT INTO scheduler_intraday VALUES(1,?) ON CONFLICT(id) DO UPDATE SET
                            enabled=excluded.enabled WHERE enabled<>excluded.enabled""", (int(intraday),))
                db.execute("""INSERT INTO scheduler_extended VALUES(1,?) ON CONFLICT(id) DO UPDATE SET
                            enabled=excluded.enabled WHERE enabled<>excluded.enabled""", (int(extended),))
                if intraday and (due := _probe_slot(now, extended=extended)) is not None:
                    self._enqueue(db, "paper_probe", due, expires=due + PROBE_WINDOW)
            for row in db.execute("SELECT * FROM jobs WHERE state IN ('starting','running') AND lease_until<=?",
                                  (current,)).fetchall():
                self._fail(db, row, "Worker lease expired before completion.", retry=True)
            for row in db.execute("""SELECT * FROM jobs WHERE state IN ('scheduled','retry_pending') AND
                                  (expires<=? OR (workflow='paper_event' AND EXISTS
                                   (SELECT 1 FROM paper_event_triggers WHERE job_id=jobs.id AND observed_at<?)))""",
                                  (current, _iso(now - EVENT_MAX_AGE))).fetchall():
                state = "failed" if row["attempt"] else "missed"
                reason = row["error"] or ("The intraday signal was stale before research could start."
                                          if row["expires"] > current else
                                          "The scheduled start window expired while the worker was unavailable.")
                db.execute("UPDATE jobs SET state=?,ended=?,error=? WHERE id=?", (state, current, reason, row["id"]))
                self._log(db, row["id"], row["attempt"], state, reason)

    def claim(self, workflows):
        if not workflows:
            return None
        with self._write() as db:
            current = self.clock()
            stamp = _iso(current)
            extended = self._extended_enabled(db)
            for row in db.execute("""SELECT * FROM jobs WHERE state IN ('scheduled','retry_pending') AND ready<=?
                                  AND expires>? ORDER BY CASE workflow WHEN 'paper_probe' THEN 0
                                  WHEN 'paper_event' THEN 2 WHEN 'paper_compare' THEN 3 ELSE 1 END, scheduled""", (stamp, stamp)):
                key = row["workflow"]
                if key not in workflows:
                    continue
                if key == "overnight_checkpoint" and not extended:
                    continue
                if key == "paper_probe" and self._event_window(current, extended) is None:
                    continue
                if key == "paper_event":
                    observed = db.execute("SELECT observed_at FROM paper_event_triggers WHERE job_id=?", (row["id"],)).fetchone()
                    window = self._event_window(current, extended)
                    if (not observed or window is None
                            or not self._recent_observation(datetime.fromisoformat(observed[0]), current, window)
                            or window.end - current < EVENT_MIN_TIME_TO_CLOSE
                            or self._event_backoff(db, current) or self._event_cooldown(db, current, except_id=row["id"])):
                        continue
                related = tuple(sorted(PAPER_LANE)) if key in PAPER_LANE else (key,)
                placeholders = ",".join("?" for _ in related)
                if db.execute(f"SELECT 1 FROM jobs WHERE workflow IN ({placeholders}) AND state IN ('starting','running')",
                              related).fetchone():
                    continue
                lease = uuid4().hex
                until = _iso(min(current + timedelta(seconds=TIMEOUT[key] + 15),
                                 datetime.fromisoformat(row["expires"])))
                db.execute("""UPDATE jobs SET state='starting', attempt=attempt+1, lease=?, lease_until=?,
                              started=?, ended=NULL WHERE id=?""", (lease, until, stamp, row["id"]))
                self._log(db, row["id"], row["attempt"] + 1, "starting")
                return dict(db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())
        return None

    def _owned(self, db, job):
        return db.execute("SELECT * FROM jobs WHERE id=? AND lease=? AND lease_until>? "
                          "AND state IN ('starting','running')",
                          (job["id"], job["lease"], _iso(self.clock()))).fetchone()

    def check(self, job):
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            if self._owned(db, job) is None:
                raise LostLease("The job no longer owns its execution lease.")

    def running(self, job):
        with self._write() as db:
            row = self._owned(db, job)
            if not row or row["state"] != "starting":
                raise LostLease("The job could not start under its current lease.")
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (row["id"],))
            self._log(db, row["id"], row["attempt"], "running")
            return {**dict(row), "state": "running"}

    def complete(self, job, output):
        encoded = json.dumps(output, allow_nan=False)
        with self._write() as db:
            row = self._owned(db, job)
            if not row or row["state"] != "running":
                raise LostLease("Completion arrived after the job lost its lease.")
            db.execute("""UPDATE jobs SET state='completed',ended=?,output=?,error=NULL,lease=NULL,
                          lease_until=NULL WHERE id=?""", (_iso(self.clock()), encoded, row["id"]))
            self._log(db, row["id"], row["attempt"], "completed")

    def fail(self, job, reason, *, retry):
        with self._write() as db:
            row = self._owned(db, job)
            if row:
                self._fail(db, row, reason, retry=retry)

    def _fail(self, db, row, reason, *, retry):
        now = self.clock()
        ready = now + timedelta(seconds=15 * 2 ** (row["attempt"] - 1))
        again = retry and row["workflow"] != "paper_compare" and row["attempt"] < MAX_ATTEMPTS and _iso(ready) < row["expires"]
        state = "retry_pending" if again else "failed"
        db.execute("""UPDATE jobs SET state=?,ended=?,ready=?,error=?,lease=NULL,lease_until=NULL
                      WHERE id=?""", (state, _iso(now), _iso(ready), reason, row["id"]))
        self._log(db, row["id"], row["attempt"], state, reason)

    def reserve_api_call(self, name, *, interval):
        """Share a conservative request-start limit across processes without holding a DB lock while sleeping."""
        with self._write() as db:
            now = self.clock().timestamp()
            row = db.execute("SELECT next_at FROM api_rate WHERE name=?", (name,)).fetchone()
            at = max(now, row[0]) if row else now
            if at - now > 5:
                return at - now
            db.execute("INSERT OR REPLACE INTO api_rate VALUES (?,?)", (name, at + interval))
            return at - now

    def diagnostics(self, *, limit=24):
        now = self.clock()
        result = {}
        for key, spec in workflow_definitions().items():
            due = next(_workflow_slots(key, spec, now, now + timedelta(days=8)), None)
            result[key] = {"name": spec["name"], "health": "unverified", "last_run": None,
                           "last_success": None, "last_failure": None,
                           "next_eastern": _label(due) if due else None}
        result["paper_check"] = {"name": "Paper Lab scheduled verification", "health": "unverified",
                                 "last_run": None, "last_success": None, "last_failure": None, "next_eastern": None}
        result["paper_entry_check"] = {**result["paper_check"], "name": "Paper Lab live-price entry verification"}
        result.update({key: {**result["paper_check"], "name": name} for key, name in INTRADAY_NAMES.items()})
        result["overnight_checkpoint"] = {**result["paper_check"], "name": CHECKPOINT["name"]}
        result["paper_compare"] = {**result["paper_check"], "name": "Paper Lab paired forward research"}
        if not self.path.is_file():
            return {"workflows": result, "recent_jobs": [], "worker_last_seen": None, "event_budget": None,
                    "intraday_enabled": False, "extended_enabled": False, "research_budget": None,
                    "deferred_signal_count": 0}
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            fields = "id,workflow,scheduled,state,attempt,started,ended,error,output"

            def clean(row):
                if row is None:
                    return None
                return {**dict(row), "output": json.loads(row["output"]) if row["output"] else None}

            for workflow, status in result.items():
                for name, condition in (("last_run", "1"), ("last_success", "state='completed'")):
                    status[name] = clean(db.execute(f"SELECT {fields} FROM jobs WHERE workflow=? AND ({condition}) "
                                                    "ORDER BY scheduled DESC LIMIT 1", (workflow,)).fetchone())
                latest = status["last_run"]
                if latest:
                    state = latest["state"]
                    status["health"] = ("working" if state == "completed" and latest["output"].get("persisted")
                                        else "unverified" if state in {"completed", "scheduled"} else state)
                failure = db.execute("""SELECT j.id,j.scheduled,l.at,l.attempt,l.state,l.detail FROM job_log l
                    JOIN jobs j ON j.id=l.id WHERE j.workflow=? AND l.state IN ('failed','missed','retry_pending')
                    ORDER BY l.seq DESC LIMIT 1""", (workflow,)).fetchone()
                status["last_failure"] = dict(failure) if failure else None
                if workflow in {"paper_check", "paper_entry_check", *INTRADAY_NAMES, "overnight_checkpoint", "paper_compare"}:
                    pending = db.execute("SELECT MIN(scheduled) FROM jobs WHERE workflow=? AND state IN ('scheduled','retry_pending')",
                                         (workflow,)).fetchone()[0]
                    status["next_eastern"] = _label(datetime.fromisoformat(pending)) if pending else None
            has_heartbeat = db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_heartbeat'").fetchone()
            cursor = db.execute("SELECT seen FROM scheduler_heartbeat WHERE id=1").fetchone() if has_heartbeat else None
            last_seen = cursor[0] if cursor else None
            online = last_seen is not None and now - datetime.fromisoformat(last_seen) < timedelta(seconds=30)
            if not online:
                for workflow in {*workflow_definitions(), *INTRADAY_NAMES, "overnight_checkpoint"}:
                    if result[workflow]["health"] in {"working", "running", "starting"}:
                        result[workflow]["health"] = "offline"
            event_budget, enabled, extended = None, False, False
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_intraday'").fetchone():
                intraday = db.execute("SELECT enabled FROM scheduler_intraday WHERE id=1").fetchone()
                enabled = bool(intraday and intraday[0])
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_extended'").fetchone():
                extended = self._extended_enabled(db)
            checkpoint = result["overnight_checkpoint"]
            if extended and checkpoint["next_eastern"] is None:
                due = next(_checkpoints(now, now + timedelta(days=8)), None)
                checkpoint["next_eastern"] = _label(due) if due else None
            if enabled and result["paper_probe"]["next_eastern"] is None:
                utc = now.astimezone(timezone.utc)
                minute = utc.replace(minute=utc.minute // 5 * 5, second=0, microsecond=0)
                next_at = next((probe for i in range(1, 288 * 8)
                                if (probe := _probe_slot(minute + timedelta(minutes=5 * i), extended=extended))), None)
                result["paper_probe"]["next_eastern"] = _label(next_at) if next_at else None
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='paper_event_triggers'").fetchone():
                window = self._event_window(now, extended)
                session = (window.trading_day if window else now.astimezone(EASTERN).date()).isoformat()
                used = db.execute("SELECT COUNT(*) FROM paper_event_triggers WHERE session_date=?", (session,)).fetchone()[0]
                started = self._last_event_start(db)
                event_budget = {"session_date": session, "events_queued": used, "daily_limit": EVENT_DAILY_LIMIT,
                                "cooldown_minutes": int(EVENT_COOLDOWN.total_seconds() // 60),
                                "last_started_at": _iso(started) if started else None,
                                "pending_job_id": self._pending_event(db, now),
                                "usage_backoff_until": self._event_backoff(db, now)}
            research_budget, deferred_count = None, 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_reservations'").fetchone():
                limits = self.research_limits
                reservations = self._analysis_reservations(db, now - timedelta(seconds=limits["window_seconds"]))
                total, optional = len(reservations), sum(row[1] for row in reservations)
                research_budget = {**limits, "used": total, "optional_used": optional,
                                   "scheduled": self._analysis_budget(db, now, limits, optional=False),
                                   "event": self._analysis_budget(db, now, limits, optional=True),
                                   "comparison": self._analysis_budget(db, now, limits, optional=True, starts=2)}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='deferred_signals'").fetchone():
                deferred_count = db.execute("SELECT COUNT(*) FROM deferred_signals WHERE expires_at>? AND resolved_at IS NULL",
                                            (_iso(now),)).fetchone()[0]
            return {"workflows": result, "worker_last_seen": last_seen, "event_budget": event_budget,
                    "intraday_enabled": enabled, "extended_enabled": extended, "research_budget": research_budget,
                    "deferred_signal_count": deferred_count,
                    "recent_jobs": [clean(row) for row in db.execute(f"SELECT {fields} FROM jobs "
                                    "ORDER BY scheduled DESC LIMIT ?", (limit,))]}


class LostLease(RuntimeError):
    """A fenced attempt may no longer publish results."""
