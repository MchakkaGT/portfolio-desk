"""Local, append-only observations of completed five-minute equity bars."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import islice
from pathlib import Path

from .data_paths import DATA_DIR
from .intraday_data import observation_session
from .market_sessions import EASTERN
from .paper_mcp import require_plain_path


INTRADAY_PATH = DATA_DIR / "intraday.sqlite3"
BAR_DURATION = timedelta(minutes=5)
MAX_BATCH_BARS = 5000
MAX_BATCH_SYMBOLS = 140
SESSION_COLUMNS = {
    "provider_session": "TEXT NOT NULL DEFAULT 'reg'",
    "market_session": "TEXT NOT NULL DEFAULT 'regular'",
    "trading_day": "TEXT",
}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS intraday_bars (
        ticker TEXT NOT NULL, start_at TEXT NOT NULL, completed_at TEXT NOT NULL,
        observed_at TEXT NOT NULL, recorded_at TEXT NOT NULL, source TEXT NOT NULL,
        open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
        volume INTEGER NOT NULL, job_id TEXT NOT NULL, batch_id TEXT NOT NULL,
        PRIMARY KEY(ticker, start_at),
        FOREIGN KEY(job_id, batch_id) REFERENCES intraday_coverage(job_id, batch_id) DEFERRABLE INITIALLY DEFERRED
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS intraday_observation_time ON intraday_bars(start_at, ticker)",
    """CREATE TABLE IF NOT EXISTS intraday_coverage (
        job_id TEXT NOT NULL, batch_id TEXT NOT NULL, recorded_at TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY(job_id, batch_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS intraday_coverage_time ON intraday_coverage(recorded_at DESC)",
) + tuple(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
    "BEGIN SELECT RAISE(ABORT,'intraday observations are append-only'); END"
    for table in ("intraday_bars", "intraday_coverage") for verb in ("UPDATE", "DELETE")
) + tuple(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} "
    f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {identity}) "
    "BEGIN SELECT RAISE(ABORT,'intraday observations are append-only'); END"
    for table, identity in (
        ("intraday_bars", "ticker=NEW.ticker AND start_at=NEW.start_at"),
        ("intraday_coverage", "job_id=NEW.job_id AND batch_id=NEW.batch_id"),
    )
)
MARKET_FIELDS = ("open", "high", "low", "close", "volume")


def _now():
    return datetime.now(timezone.utc)


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Intraday observations require timestamps with a time zone.")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _instant(value).isoformat(timespec="microseconds")


def _ticker(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,14}", value):
        raise ValueError("Intraday observations require a public uppercase equity symbol.")
    return value


def _label(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", value):
        raise ValueError(f"Invalid intraday {name}.")
    return value


def _numbers(row):
    try:
        raw = [str(row[k]) for k in MARKET_FIELDS]
        if any(len(value) > 64 for value in raw):
            raise ValueError
        prices = [Decimal(value) for value in raw]
        opened, high, low, closed, volume = prices
        if (any(not p.is_finite() or p.as_tuple().exponent < -20 or p.as_tuple().exponent > 20 for p in prices)
                or not Decimal(".00000001") <= low <= min(opened, closed) <= max(opened, closed) <= high <= 10**9
                or not 0 < volume <= 10**14 or volume != volume.to_integral_value()):
            raise ValueError
    except (InvalidOperation, KeyError, TypeError, ValueError):
        raise ValueError("invalid_ohlcv") from None
    fixed = [format(price, "f") for price in prices[:4]]
    canonical = [price.rstrip("0").rstrip(".") if "." in price else price for price in fixed]
    return {**dict(zip(MARKET_FIELDS[:4], canonical)), "volume": int(volume)}


def _bar(row, now, window_start, window_end, symbols, source, extended):
    if not isinstance(row, dict):
        raise ValueError("invalid_row")
    if row.get("interpolated") or row.get("synthetic"):
        raise ValueError("interpolated")
    try:
        ticker = _ticker(row.get("ticker", row.get("symbol")))
        provider = _label(row.get("source") or source, "bar source")
    except ValueError:
        raise ValueError("invalid_identity") from None
    if symbols and ticker not in symbols:
        raise ValueError("unrequested_symbol")
    try:
        start = _instant(row.get("start_at", row.get("begins_at")))
        end = _instant(row["completed_at"]) if row.get("completed_at") is not None else start + BAR_DURATION
        observed = _instant(row["observed_at"]) if row.get("observed_at") is not None else now
    except (OverflowError, TypeError, ValueError):
        raise ValueError("invalid_timestamp") from None
    if start.second or start.microsecond or start.minute % 5 or end - start != BAR_DURATION:
        raise ValueError("misaligned_bar")
    if not end <= observed <= now:
        raise ValueError("incomplete_bar")
    session = observation_session(start, extended=extended)
    if session is None or end > session.end:
        raise ValueError("outside_supported_session" if extended else "outside_regular_session")
    tag = row.get("session")
    if tag != session.provider_session and not (session.name == "regular" and tag in (None, "", "regular")):
        raise ValueError("invalid_session_provenance" if extended else "outside_regular_session")
    trading_day = session.trading_day.isoformat()
    if (row.get("provider_session", session.provider_session) != session.provider_session
            or row.get("market_session", session.name) != session.name
            or row.get("trading_day", trading_day) != trading_day):
        raise ValueError("invalid_session_provenance")
    if (window_start is not None and start < window_start) or (window_end is not None and end > window_end):
        raise ValueError("outside_requested_window")
    return {"ticker": ticker, "start_at": _stamp(start), "completed_at": _stamp(end),
            "observed_at": _stamp(observed), "source": provider,
            "provider_session": session.provider_session, "market_session": session.name,
            "trading_day": trading_day, **_numbers(row)}


def _json(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True, allow_nan=False)


class IntradayStore:
    def __init__(self, path=None, *, check=None, clock=_now):
        self.path = Path(path if path is not None else INTRADAY_PATH).absolute()
        self.check = check if check is not None else lambda: None
        self.clock = clock

    def _verify_paths(self):
        for suffix in ("", "-journal", "-wal", "-shm"):
            require_plain_path(self.path.with_name(self.path.name + suffix))

    @contextmanager
    def _write(self):
        self.check()
        self._verify_paths()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            try:
                self.check()
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='intraday_coverage'").fetchone():
                    for statement in SCHEMA:
                        self.check()
                        db.execute(statement)
                columns = {row["name"] for row in db.execute("PRAGMA table_info(intraday_bars)")}
                for name, declaration in SESSION_COLUMNS.items():
                    if name not in columns:
                        self.check()
                        db.execute(f"ALTER TABLE intraday_bars ADD COLUMN {name} {declaration}")
                yield db
                self.check()
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextmanager
    def _read(self):
        self._verify_paths()
        if not self.path.is_file():
            yield None
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            ready = db.execute("SELECT 1 FROM sqlite_master WHERE name='intraday_coverage'").fetchone()
            yield db if ready else None

    def record(self, job_id, bars, *, requested_symbols=(), source="robinhood", window_start=None,
               window_end=None, batch_id=None, extended=False):
        """Commit observations and a coverage receipt for a logical request in one transaction."""
        job_id = _label(job_id, "job ID")
        source = _label(source, "source")
        if isinstance(requested_symbols, str):
            raise ValueError("Requested symbols must be a sequence of tickers.")
        requested_symbols = list(islice(requested_symbols, MAX_BATCH_SYMBOLS + 1))
        if len(requested_symbols) > MAX_BATCH_SYMBOLS:
            raise ValueError(f"An intraday request can cover at most {MAX_BATCH_SYMBOLS} symbols.")
        requested = sorted({_ticker(ticker) for ticker in requested_symbols})
        requested_set = set(requested)
        now = _instant(self.clock())
        start = _instant(window_start) if window_start is not None else None
        end = _instant(window_end) if window_end is not None else None
        if start and end and start >= end:
            raise ValueError("Intraday request start must precede its end.")
        request = {"requested_symbols": requested, "source": source,
                   "window_start": _stamp(start) if start else None, "window_end": _stamp(end) if end else None}
        if extended:
            request["extended"] = True
        batch_id = _label(batch_id, "batch ID") if batch_id is not None else sha256(_json(request).encode()).hexdigest()[:24]
        inputs = list(islice(bars, MAX_BATCH_BARS + 1))
        if len(inputs) > MAX_BATCH_BARS:
            raise ValueError(f"An intraday batch can store at most {MAX_BATCH_BARS} bars.")
        validated, rejections = [], Counter()
        for row in inputs:
            try:
                validated.append(_bar(row, now, start, end, requested_set, source, extended))
            except ValueError as error:
                rejections[str(error)] += 1
        with self._write() as db:
            prior = db.execute("SELECT data FROM intraday_coverage WHERE job_id=? AND batch_id=?", (job_id, batch_id)).fetchone()
            if prior:
                data = json.loads(prior[0])
                if (any(data.get(key) != value for key, value in request.items())
                        or bool(data.get("extended")) != bool(extended)):
                    raise ValueError("An intraday batch ID was reused for a different request.")
                return {**data, "replayed": True}
            return self._record_batch(db, job_id, batch_id, max(now, _instant(self.clock())), request,
                                      validated, len(inputs), rejections)

    def _record_batch(self, db, job_id, batch_id, now, request, bars, received, rejections):
        recorded_at = _stamp(now)
        counts = Counter(inserted=0, duplicate=0, conflict=0)
        marks = {}
        for bar in bars:
            ticker, start, completed = (bar[key] for key in ("ticker", "start_at", "completed_at"))
            prior = db.execute("SELECT open,high,low,close,volume FROM intraday_bars WHERE ticker=? AND start_at=?",
                               (ticker, start)).fetchone()
            if prior is not None:
                status = "duplicate" if all(bar[key] == prior[key] for key in MARKET_FIELDS) else "conflict"
            else:
                self.check()
                db.execute("""INSERT INTO intraday_bars(ticker,start_at,completed_at,observed_at,recorded_at,source,
                    open,high,low,close,volume,job_id,batch_id,provider_session,market_session,trading_day)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ticker, start, completed, bar["observed_at"], recorded_at, bar["source"],
                     *(bar[key] for key in MARKET_FIELDS), job_id, batch_id, *(bar[key] for key in SESSION_COLUMNS)))
                status = "inserted"
            counts[status] += 1
            mark = marks.setdefault(ticker, {"first_start_at": start, "last_completed_at": completed,
                                             "inserted": 0, "duplicate": 0, "conflict": 0})
            mark["first_start_at"] = min(mark["first_start_at"], start)
            mark["last_completed_at"] = max(mark["last_completed_at"], completed)
            mark[status] += 1
        receipt = {"job_id": job_id, "batch_id": batch_id, "recorded_at": recorded_at, **request,
                   "received": received, "valid": len(bars), "rejected": sum(rejections.values()),
                   "rejections": dict(sorted(rejections.items())), **counts,
                   "observed_symbols": sorted(marks), "missing_symbols": sorted(set(request["requested_symbols"]) - marks.keys()),
                   "by_symbol": dict(sorted(marks.items()))}
        self.check()
        db.execute("INSERT INTO intraday_coverage VALUES(?,?,?,?)", (job_id, batch_id, recorded_at, _json(receipt)))
        return {**receipt, "replayed": False}

    def bars(self, ticker, *, start=None, end=None, known_at=None, limit=1000):
        """Read the most recent bars in a range, in chronological order."""
        if not 1 <= limit <= MAX_BATCH_BARS:
            raise ValueError("Invalid intraday bar limit.")
        where = ["ticker=?"]
        params = [_ticker(ticker)]
        for clause, value in (("start_at>=?", start), ("start_at<?", end), ("recorded_at<=?", known_at)):
            if value is not None:
                where.append(clause)
                params.append(_stamp(value))
        with self._read() as db:
            if db is None:
                return []
            rows = db.execute(f"SELECT * FROM intraday_bars WHERE {' AND '.join(where)} ORDER BY start_at DESC LIMIT ?",
                              (*params, limit)).fetchall()
            result = []
            for row in reversed(rows):
                bar = dict(row)
                bar.setdefault("provider_session", "reg")
                bar.setdefault("market_session", "regular")
                if not bar.get("trading_day"):
                    bar["trading_day"] = _instant(bar["start_at"]).astimezone(EASTERN).date().isoformat()
                result.append(bar)
            return result

    def coverage(self, job_id):
        with self._read() as db:
            if db is None:
                return []
            return [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM intraday_coverage WHERE job_id=? ORDER BY recorded_at,batch_id",
                (_label(job_id, "job ID"),))]

    def coverage_between(self, start, end):
        """Count jobs with usable observations saved within the inclusive window."""
        start, end = _stamp(start), _stamp(end)
        if start > end:
            raise ValueError("Intraday coverage start must not follow its end.")
        with self._read() as db:
            if db is None:
                return 0
            return db.execute("""SELECT COUNT(DISTINCT job_id) FROM intraday_coverage
                WHERE recorded_at BETWEEN ? AND ? AND json_extract(data, '$.valid') > 0""",
                (start, end)).fetchone()[0]

    def latest_coverage(self):
        with self._read() as db:
            row = db.execute("SELECT data FROM intraday_coverage ORDER BY recorded_at DESC,job_id DESC,batch_id DESC "
                             "LIMIT 1").fetchone() if db else None
            return json.loads(row[0]) if row else None

    def status(self, *, limit=12):
        """Read aggregate counts, on-disk usage and a bounded list of latest requests."""
        if not 0 <= limit <= 50:
            raise ValueError("Invalid intraday coverage limit.")
        result = {"bar_count": 0, "symbol_count": 0, "request_count": 0, "first_start_at": None,
                  "last_completed_at": None, "last_recorded_at": None, "database_bytes": 0,
                  "retention": "append_only", "last_coverage": None, "recent_coverage": []}
        with self._read() as db:
            if db is None:
                return result
            data = db.execute("""SELECT COUNT(*) AS bar_count,COUNT(DISTINCT ticker) AS symbol_count,
                MIN(start_at) AS first_start_at,MAX(completed_at) AS last_completed_at
                FROM intraday_bars""").fetchone()
            requests = db.execute("SELECT COUNT(*),MAX(recorded_at) FROM intraday_coverage").fetchone()
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
            recent = [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM intraday_coverage ORDER BY recorded_at DESC,job_id DESC,batch_id DESC LIMIT ?",
                (max(1, limit),))]
            return {**result, **dict(data), "request_count": requests[0], "last_recorded_at": requests[1],
                    "database_bytes": size * pages, "last_coverage": recent[0] if recent else None,
                    "recent_coverage": recent[:limit]}
