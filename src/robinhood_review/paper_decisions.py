"""Append-only candidate decisions and point-in-time Paper Lab assessments."""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qsl, urlsplit

from .codex_mcp import CodexMcpError
from .data_paths import DATA_DIR
from .market_sessions import EASTERN, regular_close
from .practice import benchmark_quote, fresh_quote, midpoint


DECISIONS_PATH = DATA_DIR / "paper-decisions.sqlite3"
FORECAST_WINDOW = timedelta(seconds=120)
FORECAST_REFERENCE_WINDOW = timedelta(seconds=420)
BAR_BACKLOG = timedelta(days=30)
BAR_ATTEMPTS = 3
PRIVATE_KEYS = re.compile(r"account|credential|password|secret|token|cookie|holding|position_size|trade_history", re.I)
LABEL = re.compile(r"[a-zA-Z][a-zA-Z0-9_.:-]{0,79}")
DECISION_STAGES = ("execution", "analyst", "brief_validation", "research_save", "research_readiness",
                   "quantitative_screen", "calendar", "discovery_source", "analyst_response",
                   "intraday_trigger", "intraday_detection", "quantitative_evidence", "shadow_signal_evaluation",
                   "experiment_capture", "paired_forecast")
LEARNING_LABELS = {
    "source": frozenset({"sp500", "sp500_rotation", "earnings", "news", "market", "combined", "research", "recovery",
                         "intraday_trigger"}),
    "stage": frozenset(DECISION_STAGES),
    "disposition": frozenset({"accepted", "rejected", "skipped", "unavailable", "pass"}),
    "category": frozenset({"research", "schedule", "weak_signal", "missing_data", "stale", "stale_information",
                           "capacity", "risk", "liquidity", "validation", "storage"}),
    "policy": frozenset({"earnings-regular-v2", "market-and-earnings-v3", "market-and-earnings-intraday-v1",
                         "extended-equities-v1", "public-briefs-v2"}),
    "model": frozenset({"gpt-6.1-sol"}),
}
LEARNING_REASONS = frozenset({
    "event_window_open", "event_window_unavailable", "deep_research_shortlist", "below_research_priority",
    "source_unavailable", "official_history_unavailable", "invalid_official_history", "awaiting_history",
    "research_inputs_available", "research_inputs_unavailable", "model_omitted_ticker", "model_pass",
    "weak_signal", "conflicting_evidence", "risk", "missing_data", "stale_information",
    "unsupported_strategy", "insufficient_corroborated_thesis", "actionable_forecast_unavailable",
    "model_proposed_entry", "existing_position", "insufficient_job_time", "research_dependency_unavailable",
    "per_run_entry_limit", "earnings_overlap", "share_cost_exceeds_risk", "market_data_unavailable",
    "filled", "existing_fill", "existing_prediction", "blocked", "diagnostics_only", "brief_saved",
    "missing_primary_source", "missing_independent_source", "sources_not_distinct", "missing_independent_stance",
    "forecast_contract_incomplete", "forecast_reference_unavailable",
})
SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    ticker TEXT,
    source TEXT NOT NULL,
    stage TEXT NOT NULL,
    disposition TEXT NOT NULL,
    data TEXT NOT NULL,
    UNIQUE(job_id, case_key)
);
CREATE TABLE IF NOT EXISTS horizons (
    decision_id INTEGER NOT NULL REFERENCES decisions(id),
    name TEXT NOT NULL,
    start_at TEXT NOT NULL,
    target_at TEXT NOT NULL,
    PRIMARY KEY(decision_id, name)
);
CREATE INDEX IF NOT EXISTS horizons_due ON horizons(target_at, name, decision_id);
CREATE TABLE IF NOT EXISTS assessments (
    decision_id INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY(decision_id, horizon),
    FOREIGN KEY(decision_id, horizon) REFERENCES horizons(decision_id, name)
);
CREATE TABLE IF NOT EXISTS missing_bars (
    decision_id INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    checked_day TEXT NOT NULL,
    PRIMARY KEY(decision_id, horizon, checked_day),
    FOREIGN KEY(decision_id, horizon) REFERENCES horizons(decision_id, name)
);
""" + "".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()} BEFORE {operation} ON {table} "
    "BEGIN SELECT RAISE(ABORT, 'decision journal is append-only'); END;\n"
    for table in ("decisions", "horizons", "assessments", "missing_bars") for operation in ("UPDATE", "DELETE")
) + "".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} "
    f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {identity}) "
    "BEGIN SELECT RAISE(ABORT, 'decision journal is append-only'); END;\n"
    for table, identity in (
        ("decisions", "id=NEW.id OR (job_id=NEW.job_id AND case_key=NEW.case_key)"),
        ("horizons", "decision_id=NEW.decision_id AND name=NEW.name"),
        ("assessments", "decision_id=NEW.decision_id AND horizon=NEW.horizon"),
        ("missing_bars", "decision_id=NEW.decision_id AND horizon=NEW.horizon AND checked_day=NEW.checked_day"),
    )
)


def _now():
    return datetime.now(timezone.utc)


def _noop():
    pass


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("A timestamp with a time zone is required.")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _instant(value).isoformat(timespec="microseconds")


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Expected a finite numeric value.") from None
    if not number.is_finite() or not Decimal("-1e18") <= number <= Decimal("1e18"):
        raise ValueError("Expected a finite numeric value.")
    return number


def _price(value):
    number = _decimal(value)
    if number < Decimal("0.00000001"):
        raise ValueError("A positive price is required.")
    return number


def _label(value, name):
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise ValueError(f"Invalid {name} label.")
    return value


def public_url(value):
    """Validate the scope of a cited link without requesting its contents."""
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".")
        if (url.scheme != "https" or not host or url.username is not None or url.password is not None or url.port not in (None, 443)
                or any(c.isspace() for c in value) or any(PRIVATE_KEYS.search(key) for key, _ in parse_qsl(url.query))):
            raise ValueError
        try:
            ip = ip_address(host)
        except ValueError:
            if "." not in host or host.endswith((".local", ".internal", ".localhost")) or "\\" in host:
                raise ValueError from None
        else:
            if not ip.is_global:
                raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Evidence links must point to public HTTPS sources without credentials.") from None
    return value


def _json_public(value, *, depth=0):
    if depth > 7:
        raise ValueError("Decision evidence is nested too deeply.")
    if isinstance(value, dict):
        if len(value) > 48 or any(not isinstance(k, str) or len(k) > 90 or PRIVATE_KEYS.search(k) for k in value):
            raise ValueError("Decision evidence must contain only bounded, public fields.")
        for key, item in value.items():
            if item is not None and (key == "url" or key.endswith("_url")):
                if not isinstance(item, str):
                    raise ValueError("Evidence links must be strings.")
                public_url(item)
        return {k: _json_public(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) > 48:
            raise ValueError("Too many values in decision evidence.")
        return [_json_public(v, depth=depth + 1) for v in value]
    if isinstance(value, Decimal):
        return str(_decimal(value))
    if isinstance(value, str) and len(value) > 1600:
        raise ValueError("Decision evidence text is too long.")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Decision evidence must be JSON data.")


def _dump(data):
    encoded = json.dumps(data, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 24000:
        raise ValueError("Decision evidence exceeds 24 KB.")
    return encoded


def _market_horizons(recorded):
    day = recorded.astimezone(EASTERN).date()
    closes = []
    for offset in range(21):
        session = day + timedelta(days=offset)
        close = regular_close(session)
        if close is None:
            continue
        instant = datetime.combine(session, close, EASTERN)
        if instant >= recorded:
            closes.append(instant)
        if len(closes) == 6:
            break
    return [(name, closes[0], closes[n]) for name, n in (("1_session", 1), ("5_sessions", 5)) if len(closes) > n]


def _point(price, as_of, upper, lower):
    if price is None and as_of is None:
        return None
    at = _instant(as_of)
    if not lower <= at <= upper:
        raise ValueError("Price observation falls outside its permitted window.")
    return {"price": str(_price(price)), "as_of": _stamp(at)}


def _forecast(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("direction") not in ("up", "down", "flat"):
        raise ValueError("A forecast needs an explicit up, down or flat direction.")
    result = {"direction": raw["direction"]}
    if raw.get("expected_return_pct") is not None:
        expected = _decimal(raw["expected_return_pct"])
        if expected < -100:
            raise ValueError("A price decline cannot exceed 100%.")
        result["expected_return_pct"] = str(expected)
    if raw.get("confidence") is not None:
        confidence = _decimal(raw["confidence"])
        if not 0 <= confidence <= 1:
            raise ValueError("Confidence must be a probability.")
        result["confidence"] = str(confidence)
    quantitative = {"expected_return_range_pct", "probability_up", "probability_basis", "uncertainty", "evidence_basis"}
    if quantitative.intersection(raw):
        if not quantitative.issubset(raw) or "expected_return_pct" not in result or "confidence" not in result:
            raise ValueError("A quantitative forecast needs its range, probability, evidence and uncertainty.")
        expected = _decimal(result["expected_return_pct"])
        if result["direction"] != ("up" if expected > Decimal('.25') else "down" if expected < Decimal('-.25') else "flat"):
            raise ValueError("Forecast direction must agree with its signed expected return.")
        interval = raw["expected_return_range_pct"]
        if not isinstance(interval, dict) or set(interval) != {"low", "high", "coverage"}:
            raise ValueError("A return interval needs low, high and nominal coverage.")
        low, high, coverage = (_decimal(interval[k]) for k in ("low", "high", "coverage"))
        if not -100 <= low <= _decimal(result["expected_return_pct"]) <= high or not low < high or not 0 < coverage < 1:
            raise ValueError("The return interval must contain the expected return and have valid coverage.")
        probability = _decimal(raw["probability_up"])
        if not 0 <= probability <= 1:
            raise ValueError("The probability of a gain above 0.25% must be between zero and one.")
        confidence = _decimal(result["confidence"])
        if (result["direction"] == "up" and abs(confidence - probability) > Decimal('.000001')
                or result["direction"] != "up" and confidence + probability > Decimal('1.000001')):
            raise ValueError("Forecast category probabilities are inconsistent.")
        for key in ("probability_basis", "uncertainty"):
            if not isinstance(raw[key], str) or not raw[key].strip() or len(raw[key]) > 1500:
                raise ValueError("A quantitative forecast needs bounded probability basis and uncertainty text.")
        evidence = raw["evidence_basis"]
        if (not isinstance(evidence, list) or not 1 <= len(evidence) <= 8
                or any(not isinstance(v, str) or not v.strip() or len(v) > 1200 for v in evidence)):
            raise ValueError("A quantitative forecast needs one to eight bounded evidence statements.")
        result.update(expected_return_range_pct={"low": str(low), "high": str(high), "coverage": str(coverage)},
                      probability_up=str(probability), probability_basis=raw["probability_basis"],
                      uncertainty=raw["uncertainty"], evidence_basis=evidence,
                      calibration_status="unvalidated_subjective_estimate")
    return result


def _decode(row):
    return {**{k: row[k] for k in row.keys() if k != "data"}, **json.loads(row["data"])}


class DecisionJournal:
    def __init__(self, path=DECISIONS_PATH, *, check=None, clock=_now):
        self.path = Path(path).absolute()
        self.check = check if check is not None else _noop
        self.clock = clock

    @contextmanager
    def _write(self):
        self.check()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=15, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            # Initialize within the same write transaction as the decision/outcome.
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            self.check()
            try:
                yield db
                self.check()
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextmanager
    def _read(self):
        if not self.path.is_file():
            yield None
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
                yield None
            else:
                yield db

    def record(self, job_id, case_key, *, source, stage, disposition, reasons, ticker=None,
               policy, model=None, evidence=None, horizon_at=None, reference_price=None,
               reference_as_of=None, forecast=None, benchmark_price=None, benchmark_as_of=None,
               decision_at=None):
        """Persist one decision under a stable job and pipeline key. Retries return the original."""
        if any(not isinstance(k, str) or not k.strip() or len(k) > 180 for k in (job_id, case_key)):
            raise ValueError("A short stable job ID and case key are required.")
        now = _instant(self.clock())
        with self._write() as db:
            prior = db.execute("SELECT * FROM decisions WHERE job_id=? AND case_key=?", (job_id, case_key)).fetchone()
            if prior:
                return _decode(prior)
            if ticker is not None and (not isinstance(ticker, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,14}", ticker)):
                raise ValueError("Ticker must be a public uppercase identifier.")
            if not isinstance(reasons, (list, tuple)) or not 1 <= len(reasons) <= 12:
                raise ValueError("A decision needs one to twelve reasons.")
            for reason in reasons:
                if (not isinstance(reason, dict) or not set(reason) <= {"code", "category", "message", "threshold", "observed"}
                        or not isinstance(reason.get("message"), str) or not reason["message"].strip()):
                    raise ValueError("Each reason needs a code and a message.")
                _label(reason.get("code"), "reason")
                if reason.get("category") is not None:
                    _label(reason["category"], "reason category")
            if evidence is not None and not isinstance(evidence, dict):
                raise ValueError("Supply a public evidence object.")
            decided = _instant(decision_at) if decision_at is not None else now
            if decided > now:
                raise ValueError("A decision cannot be recorded in advance.")
            horizons = _market_horizons(decided) if ticker else []
            declared = _forecast(forecast)
            reference = _point(reference_price, reference_as_of, decided, decided - FORECAST_REFERENCE_WINDOW)
            baseline = _point(benchmark_price, benchmark_as_of, decided, decided - FORECAST_REFERENCE_WINDOW)
            if declared is not None:
                if not ticker or reference is None or horizon_at is None or _instant(horizon_at) <= now:
                    raise ValueError("Forecasts need a ticker, a fresh predecision price and a future horizon.")
                horizons.append(("forecast", _instant(reference["as_of"]), _instant(horizon_at)))
            data = {"decision_at": _stamp(decided), "policy": _label(policy, "policy"),
                    "model": _label(model, "model") if model else None,
                    "reasons": _json_public(reasons), "evidence": _json_public(evidence or {}),
                    "forecast": declared, "reference": reference, "benchmark_reference": baseline,
                    "horizons": {name: {"start_at": _stamp(start), "target_at": _stamp(target)}
                                 for name, start, target in horizons}}
            self.check()
            decision_id = db.execute("""INSERT INTO decisions
                    (job_id,case_key,recorded_at,ticker,source,stage,disposition,data) VALUES(?,?,?,?,?,?,?,?)""",
                (job_id, case_key, _stamp(now), ticker, _label(source, "source"), _label(stage, "stage"),
                 _label(disposition, "disposition"), _dump(data))).lastrowid
            for name, start, target in horizons:
                self.check()
                db.execute("INSERT INTO horizons VALUES(?,?,?,?)", (decision_id, name, _stamp(start), _stamp(target)))
            return _decode(db.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone())

    def intraday_signals(self, start, end):
        """Summarize recorded signals known by a checkpoint, deduplicated by ticker."""
        with self._read() as db:
            if db is None:
                return []
            rows = db.execute("""SELECT * FROM decisions WHERE stage='intraday_detection'
                              AND recorded_at BETWEEN ? AND ? ORDER BY recorded_at DESC, id DESC LIMIT 250""",
                              (_stamp(start), _stamp(end)))
            result = {}
            for raw in rows:
                row = _decode(raw)
                item = row["evidence"]["trigger"]
                reason = row["reasons"][0]["code"]
                if reason in {"canonical_bar_conflict", "bar_archive_incomplete", "stale"}:
                    continue
                result.setdefault(row["ticker"], {"ticker": row["ticker"], "signal": item["reason"],
                                                   "observed_at": item["observed_at"], "disposition": reason})
                if len(result) >= 16:
                    break
            return list(result.values())

    def for_job(self, job_id, *, stage=None, limit=None):
        """Return machine-readable records for one run, optionally restricted to a stage."""
        where = "job_id=?" if stage is None else "job_id=? AND stage=?"
        params = (job_id,) if stage is None else (job_id, stage)
        cap = "" if limit is None else " LIMIT ?"
        if limit is not None:
            params += (limit,)
        with self._read() as db:
            return self._with_outcomes(db, db.execute(f"SELECT * FROM decisions WHERE {where} ORDER BY id{cap}", params)) if db else []

    def _with_outcomes(self, db, source):
        now = _instant(self.clock())
        result = []
        for raw in source:
            row = _decode(raw)
            outcomes = [_decode(a) for a in db.execute(
                "SELECT * FROM assessments WHERE decision_id=? ORDER BY horizon", (row["id"],))]
            observed = {a["horizon"] for a in outcomes}
            missed = dict(db.execute("SELECT horizon,COUNT(*) FROM missing_bars WHERE decision_id=? GROUP BY horizon",
                                     (row["id"],)))
            for name, horizon in row["horizons"].items():
                target = _instant(horizon["target_at"])
                expired = now > target + (FORECAST_WINDOW if name == "forecast" else BAR_BACKLOG)
                horizon["status"] = ("observed" if name in observed else "unavailable"
                                     if expired or missed.get(name, 0) >= BAR_ATTEMPTS else "waiting")
            row["assessments"] = outcomes
            result.append(row)
        return result

    def dashboard(self, *, per_stage=4):
        """Sample different stages from the latest paper run without returning the whole screen."""
        with self._read() as db:
            latest = db.execute("SELECT job_id,recorded_at FROM decisions WHERE job_id LIKE 'paper-%' "
                                "AND job_id NOT LIKE 'paper-probe-%' "
                                "ORDER BY recorded_at DESC, id DESC LIMIT 1").fetchone() if db else None
            if latest is None:
                return {"job_id": None, "record_count": 0, "distribution": [], "recent": []}
            job_id = latest["job_id"]
            counts = defaultdict(dict)
            for stage, disposition, count in db.execute("SELECT stage,disposition,COUNT(*) FROM decisions "
                                                        "WHERE job_id=? GROUP BY stage,disposition", (job_id,)):
                counts[stage][disposition] = count
            stages = [s for s in DECISION_STAGES if s in counts] + sorted(set(counts) - set(DECISION_STAGES))
            shown = []
            for stage in stages:
                # Include one representative of each disposition before additional rows.
                rows = db.execute("""SELECT id, job_id, case_key, recorded_at, ticker, source, stage, disposition, data
                    FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY disposition ORDER BY id DESC) AS position
                          FROM decisions WHERE job_id=? AND stage=?) ORDER BY position,id DESC LIMIT ?""",
                    (job_id, stage, per_stage))
                shown.extend(self._with_outcomes(db, rows))
            return {"job_id": job_id, "recorded_at": latest["recorded_at"],
                    "record_count": sum(sum(row.values()) for row in counts.values()),
                    "distribution": [{"stage": stage, "counts": counts[stage]} for stage in stages], "recent": shown}

    def learning_evidence(self):
        """Build descriptive evidence for the next research call using labels and aggregates only."""
        with self._read() as db:
            if db is None:
                return _learning_summary([], {})
            records = db.execute("""SELECT id,job_id,case_key,ticker,source,stage,disposition,
                    json_extract(data,'$.policy') AS policy, json_extract(data,'$.model') AS model,
                    json_extract(data,'$.reasons') AS reasons
                FROM decisions WHERE recorded_at>=? AND job_id LIKE 'paper-%'
                AND source NOT IN ('holding','holdings','watch','watchlist','ticker_risk','paired_research')
                AND stage NOT IN ('paired_forecast','experiment_capture')
                ORDER BY id DESC LIMIT 4000""", (_stamp(_instant(self.clock()) - timedelta(days=90)),)).fetchall()
            if not records:
                return _learning_summary([], {})
            scored = db.execute("""SELECT a.decision_id,
                    json_extract(a.data,'$.direction_correct') AS direction_correct,
                    json_extract(a.data,'$.absolute_magnitude_error_pp') AS magnitude_error
                FROM assessments a JOIN decisions d ON a.decision_id=d.id
                WHERE a.horizon='forecast' AND a.decision_id>=? AND d.job_id LIKE 'paper-%'
                    AND d.stage!='paired_forecast'""",
                (records[-1]["id"],))
            return _learning_summary(records, {r["decision_id"]: dict(r) for r in scored})

    def evaluation_records(self):
        """Export scored forecasts with the quantitative context actually available before them."""
        with self._read() as db:
            if db is None:
                return []
            result = []
            rows = db.execute("""SELECT d.id,d.job_id,d.ticker,d.source,d.stage,d.disposition,d.recorded_at,
                    COALESCE(json_extract(d.data,'$.decision_at'),d.recorded_at) AS prediction_at,
                    json_extract(d.data,'$.policy') AS policy, json_extract(d.data,'$.model') AS model,
                    json_extract(d.data,'$.evidence.analysis_version') AS analysis_version,
                    json_extract(a.data,'$.end.as_of') AS outcome_at, a.recorded_at AS label_available_at,
                    json_extract(a.data,'$.market_return_pct') AS market_return_pct,
                    json_extract(a.data,'$.absolute_magnitude_error_pp') AS absolute_magnitude_error_pp,
                    json_extract(d.data,'$.forecast.expected_return_range_pct') AS expected_return_range_pct,
                    json_extract(d.data,'$.forecast.probability_up') AS probability_up,
                    json_extract(a.data,'$.up_probability_brier') AS up_probability_brier,
                    json_extract(a.data,'$.return_interval_covered') AS return_interval_covered,
                    json_extract(a.data,'$.return_interval_score_pp') AS return_interval_score_pp,
                    json_extract(a.data,'$.direction_correct') AS direction_correct
                FROM assessments a JOIN decisions d ON a.decision_id=d.id
                WHERE a.horizon='forecast' AND d.stage!='paired_forecast'
                    AND json_type(a.data,'$.direction_correct') IN ('true','false')
                ORDER BY prediction_at,d.id""")
            for row in rows:
                linked = self._evaluation_features(db, row)
                result.append({**dict(row), **linked,
                               "analysis_version": row["analysis_version"] or linked["quantitative_version"],
                               "direction_correct": bool(row["direction_correct"])})
            return result

    @staticmethod
    def _evaluation_features(db, decision):
        """Never attach a later retry, another ticker, or backdated future evidence."""
        at = decision["prediction_at"]
        raw = db.execute("""SELECT * FROM decisions WHERE job_id=? AND ticker=?
            AND stage='quantitative_evidence' AND id<? AND recorded_at<=?
            AND COALESCE(json_extract(data,'$.decision_at'),recorded_at)<=?
            ORDER BY recorded_at DESC,id DESC LIMIT 1""",
            (decision["job_id"], decision["ticker"], decision["id"], at, at)).fetchone()
        feature = _decode(raw) if raw is not None else None
        return {"features_as_of": feature["recorded_at"] if feature else at,
                "feature_record_id": feature["id"] if feature else None,
                "quantitative_version": feature["evidence"].get("version") if feature else None,
                "quantitative_features": feature["evidence"] if feature else None}

    def signal_evaluation_records(self):
        """Export all shadow dispositions and descriptive, fixed-horizon market outcomes.

        Waiting or unavailable labels remain null. Filter outcome_status='observed'
        before chronological_split; these market returns are neither trade P&L nor
        correctness labels for a forecast. This export does not train or promote a policy.
        """
        with self._read() as db:
            if db is None:
                return []
            decisions = self._with_outcomes(db, db.execute("""SELECT * FROM decisions
                WHERE stage='shadow_signal_evaluation' ORDER BY recorded_at,id"""))
            result = []
            for decision in decisions:
                predicted = decision.get("decision_at", decision["recorded_at"])
                linked = self._evaluation_features(db, {**decision, "prediction_at": predicted})
                outcomes = {a["horizon"]: a for a in decision["assessments"]}
                for name, horizon in decision["horizons"].items():
                    if name not in {"1_session", "5_sessions"}:
                        continue
                    observed = outcomes.get(name)
                    result.append({
                        "id": f"signal:{decision['id']}:{name}", "decision_id": decision["id"],
                        **{key: decision[key] for key in ("job_id", "ticker", "source", "stage", "disposition",
                                                          "policy", "model", "reasons")},
                        "analysis_version": decision["evidence"].get("analysis_version") or linked["quantitative_version"],
                        "decision_evidence": decision["evidence"], **linked,
                        "prediction_at": predicted, "horizon": name, "outcome_status": horizon["status"],
                        "market_start_at": horizon["start_at"], "planned_outcome_at": horizon["target_at"],
                        "outcome_at": observed["end"]["as_of"] if observed else None,
                        "label_available_at": observed["recorded_at"] if observed else None,
                        "outcome_mode": "market_observation",
                        **{key: observed.get(key) if observed else None for key in
                           ("market_return_pct", "benchmark_return_pct", "active_return_pp")},
                    })
            return result

    def pending(self, *, forecasts=False, limit=96):
        now = _instant(self.clock())
        after = now - (FORECAST_WINDOW if forecasts else BAR_BACKLOG)
        operator = "=" if forecasts else "!="
        attempts = "" if forecasts else """AND NOT EXISTS (SELECT 1 FROM missing_bars m
            WHERE m.decision_id=d.id AND m.horizon=h.name AND m.checked_day=?)
            AND (SELECT COUNT(*) FROM missing_bars m WHERE m.decision_id=d.id AND m.horizon=h.name) < ?"""
        args = (_stamp(after), _stamp(now), limit) if forecasts else (
            _stamp(after), _stamp(now), now.astimezone(EASTERN).date().isoformat(), BAR_ATTEMPTS, limit)
        with self._read() as db:
            if db is None:
                return []
            return [dict(r) for r in db.execute(f"""SELECT d.id, d.ticker, h.name, h.start_at, h.target_at
                FROM horizons h JOIN decisions d ON h.decision_id=d.id
                LEFT JOIN assessments a ON h.decision_id=a.decision_id AND h.name=a.horizon
                WHERE a.decision_id IS NULL AND h.name {operator} 'forecast' AND h.target_at BETWEEN ? AND ?
                {attempts} ORDER BY h.target_at, d.id LIMIT ?""", args)]

    def record_missing_bars(self, horizons):
        checked_day = _instant(self.clock()).astimezone(EASTERN).date().isoformat()
        with self._write() as db:
            for row in horizons:
                decision, name = row["id"], row["name"]
                attempts = [r[0] for r in db.execute("SELECT checked_day FROM missing_bars WHERE decision_id=? AND horizon=?",
                                                     (decision, name))]
                if checked_day not in attempts and len(attempts) < BAR_ATTEMPTS:
                    self.check()
                    db.execute("INSERT INTO missing_bars VALUES(?,?,?)", (decision, name, checked_day))

    def observe(self, decision_id, horizon, *, start, end, benchmark_start=None, benchmark_end=None):
        """Append one observation without ever revising a decision or its first outcome."""
        with self._write() as db:
            return self._observe(db, decision_id, horizon, start, end, benchmark_start, benchmark_end)

    def _observe_batch(self, rows):
        if not rows:
            return []
        with self._write() as db:
            return [self._observe(db, *row) for row in rows]

    def _observe(self, db, decision_id, horizon, start, end, benchmark_start, benchmark_end):
        prior = db.execute("SELECT * FROM assessments WHERE decision_id=? AND horizon=?", (decision_id, horizon)).fetchone()
        if prior:
            return _decode(prior)
        row = db.execute("SELECT d.*, h.start_at, h.target_at FROM decisions d JOIN horizons h ON h.decision_id=d.id "
                         "WHERE d.id=? AND h.name=?", (decision_id, horizon)).fetchone()
        if row is None:
            raise ValueError("The decision has no such predefined horizon.")
        decision = _decode(row)
        now = _instant(self.clock())
        begin, target = (_instant(decision[k]) for k in ("start_at", "target_at"))
        is_forecast = horizon == "forecast"
        if now < target:
            raise ValueError("The predefined horizon is not complete.")
        upper = min(now, target + FORECAST_WINDOW) if is_forecast else target
        if is_forecast:
            start, benchmark_start = decision["reference"], decision["benchmark_reference"]
        elif start:
            start = _point(start["price"], start["as_of"], begin, begin)
            benchmark_start = _point(benchmark_start["price"], benchmark_start["as_of"], begin, begin) if benchmark_start else None
        end = _point(end["price"], end["as_of"], upper, target)
        benchmark_end = _point(benchmark_end["price"], benchmark_end["as_of"], upper, target) if benchmark_end else None
        if not start:
            raise ValueError("The horizon needs its original reference observation.")
        actual = (Decimal(end["price"]) / Decimal(start["price"]) - 1) * 100
        market = ((Decimal(benchmark_end["price"]) / Decimal(benchmark_start["price"]) - 1) * 100
                  if benchmark_start and benchmark_end else None)
        predicted = decision["forecast"] if is_forecast else None
        direction = "up" if actual > Decimal(".25") else "down" if actual < Decimal("-.25") else "flat"
        expected = predicted.get("expected_return_pct") if predicted else None
        data = {"mode": "forecast" if is_forecast else "market_observation",
                "source": "Robinhood displayed quote" if is_forecast else "Robinhood completed regular OHLCV bar close (split adjusted)",
                "target_at": _stamp(target), "start": start, "end": end,
                "benchmark_start": benchmark_start, "benchmark_end": benchmark_end,
                "market_return_pct": float(actual), "benchmark_return_pct": float(market) if market is not None else None,
                "active_return_pp": float(actual - market) if market is not None else None,
                "direction": direction, "direction_correct": direction == predicted["direction"] if predicted else None,
                "absolute_return_error_pp": float(abs(actual - Decimal(expected))) if expected is not None else None,
                "absolute_magnitude_error_pp": float(abs(abs(actual) - abs(Decimal(expected)))) if expected is not None else None}
        probability = predicted.get("probability_up") if predicted else None
        interval = predicted.get("expected_return_range_pct") if predicted else None
        data["up_probability_brier"] = (float((Decimal(probability) - int(actual > Decimal('.25'))) ** 2)
                                          if probability is not None else None)
        data["return_interval_covered"] = None
        data["return_interval_score_pp"] = None
        if interval:
            low, high, coverage = (Decimal(interval[k]) for k in ("low", "high", "coverage"))
            # Proper central-interval score: narrower ranges are rewarded only
            # when they cover outcomes. Merely making a huge range is costly.
            penalty = max(low - actual, actual - high, Decimal(0)) * 2 / (1 - coverage)
            data.update(return_interval_covered=low <= actual <= high,
                        return_interval_score_pp=float(high - low + penalty),
                        return_interval_nominal_coverage=float(coverage))
        self.check()
        db.execute("INSERT INTO assessments VALUES(?,?,?,?)", (decision_id, horizon, _stamp(now), _dump(data)))
        return {"decision_id": decision_id, "horizon": horizon, "recorded_at": _stamp(now), **data}

    def summary(self, *, limit=40):
        with self._read() as db:
            if db is None:
                return {"decision_count": 0, "assessed_count": 0, "unobserved_due_count": 0,
                        "by_source": {}, "by_reason": {}, "by_reason_category": {},
                        "by_stage": {}, "by_disposition": {}, "by_horizon": {}, "recent": [],
                        "experimental_forecast_assessments": 0,
                        "metrics": {"direction_sample_size": 0, "direction_correct": 0, "direction_accuracy": None,
                                    "magnitude_sample_size": 0, "mean_absolute_magnitude_error_pp": None,
                                    "up_probability_sample_size": 0, "up_probability_brier": None,
                                    "return_interval_sample_size": 0, "return_interval_coverage": None,
                                    "mean_return_interval_score_pp": None}}
            recent = self._with_outcomes(db, db.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)))
            reason_counts = dict(db.execute("SELECT json_extract(r.value,'$.code'), COUNT(*) FROM decisions d "
                                            "JOIN json_each(d.data,'$.reasons') r GROUP BY 1 ORDER BY 2 DESC"))
            categories = dict(db.execute("SELECT json_extract(r.value,'$.category'), COUNT(*) FROM decisions d "
                                         "JOIN json_each(d.data,'$.reasons') r WHERE json_extract(r.value,'$.category') "
                                         "IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"))
            direction, correct, magnitude, mae = db.execute("""SELECT
                    COUNT(json_extract(a.data,'$.direction_correct')),
                    COALESCE(SUM(json_extract(a.data,'$.direction_correct')),0),
                    COUNT(json_extract(a.data,'$.absolute_magnitude_error_pp')),
                    AVG(json_extract(a.data,'$.absolute_magnitude_error_pp'))
                FROM assessments a JOIN decisions d ON d.id=a.decision_id
                WHERE a.horizon='forecast' AND d.stage!='paired_forecast'""").fetchone()
            probability_n, brier, interval_n, covered, interval_score = db.execute("""SELECT
                    COUNT(json_extract(a.data,'$.up_probability_brier')),
                    AVG(json_extract(a.data,'$.up_probability_brier')),
                    COUNT(json_extract(a.data,'$.return_interval_covered')),
                    AVG(json_extract(a.data,'$.return_interval_covered')),
                    AVG(json_extract(a.data,'$.return_interval_score_pp'))
                FROM assessments a JOIN decisions d ON d.id=a.decision_id
                WHERE a.horizon='forecast' AND d.stage!='paired_forecast'""").fetchone()
            return {"decision_count": db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0],
                    "assessed_count": db.execute("SELECT COUNT(*) FROM assessments").fetchone()[0],
                    "unobserved_due_count": db.execute("SELECT COUNT(*) FROM horizons h LEFT JOIN assessments a "
                                                      "ON h.decision_id=a.decision_id AND h.name=a.horizon "
                                                      "WHERE a.decision_id IS NULL AND h.target_at<=?",
                                                      (_stamp(self.clock()),)).fetchone()[0],
                    "by_source": dict(db.execute("SELECT source,COUNT(*) FROM decisions GROUP BY source")),
                    "by_stage": dict(db.execute("SELECT stage,COUNT(*) FROM decisions GROUP BY stage")),
                    "by_disposition": dict(db.execute("SELECT disposition,COUNT(*) FROM decisions GROUP BY disposition")),
                    "by_reason": reason_counts,
                    "by_reason_category": categories,
                    "by_horizon": dict(db.execute("SELECT horizon,COUNT(*) FROM assessments GROUP BY horizon")),
                    "experimental_forecast_assessments": db.execute(
                        "SELECT COUNT(*) FROM assessments a JOIN decisions d ON d.id=a.decision_id "
                        "WHERE a.horizon='forecast' AND d.stage='paired_forecast'").fetchone()[0],
                    "metrics": {"direction_sample_size": direction, "direction_correct": correct,
                                "direction_accuracy": correct / direction if direction else None,
                                "magnitude_sample_size": magnitude, "mean_absolute_magnitude_error_pp": mae,
                                "up_probability_sample_size": probability_n, "up_probability_brier": brier,
                                "return_interval_sample_size": interval_n, "return_interval_coverage": covered,
                                "mean_return_interval_score_pp": interval_score},
                    "recent": recent}


def _learning_label(field, value):
    return value if value in LEARNING_LABELS[field] else "other" if value is not None else "unspecified"


def _learning_counts(records):
    return {"records": len(records), "jobs": len({r["job_id"] for r in records}),
            "distinct_candidates": len({r["ticker"] for r in records if r["ticker"]})}


def _learning_scores(records, scored):
    rows = [r for r in records if r["id"] in scored]
    counts = _learning_counts(rows)
    directions = [scored[r["id"]]["direction_correct"] for r in rows if scored[r["id"]]["direction_correct"] is not None]
    errors = [scored[r["id"]]["magnitude_error"] for r in rows if scored[r["id"]]["magnitude_error"] is not None]
    sufficient = counts["jobs"] >= 3 and counts["distinct_candidates"] >= 5
    return {"scored_forecasts": counts["records"], "jobs": counts["jobs"], "distinct_candidates": counts["distinct_candidates"],
            "direction_samples": len(directions), "magnitude_samples": len(errors),
            "direction_accuracy": round(sum(directions) / len(directions), 4) if sufficient and len(directions) >= 10 else None,
            "mean_absolute_magnitude_error_pp": round(sum(errors) / len(errors), 4) if sufficient and len(errors) >= 10 else None}


def _learning_summary(records, scores):
    unique = {}
    for row in records:
        # Query orders newest first so retries don't count more blocks or decisions.
        key = (row["job_id"], re.sub(r"^attempt:\d+:", "", row["case_key"]))
        unique.setdefault(key, row)
    current = list(unique.values())
    dimensions = {name: defaultdict(list) for name in ("by_source", "by_stage_disposition", "by_reason", "by_policy_model")}
    for row in current:
        source, stage, disposition, policy, model = (_learning_label(k, row[k]) for k in (
            "source", "stage", "disposition", "policy", "model"))
        dimensions["by_source"][(source,)].append(row)
        dimensions["by_stage_disposition"][(stage, disposition)].append(row)
        dimensions["by_policy_model"][(policy, model)].append(row)
        reasons = set()
        for reason in json.loads(row["reasons"] or "[]"):
            category = _learning_label("category", reason.get("category"))
            code = reason.get("code")
            reasons.add((category, code if code in LEARNING_REASONS else "other"))
        for key in reasons:
            dimensions["by_reason"][key].append(row)

    def summarize(name, labels):
        result = []
        for group, rows in sorted(dimensions[name].items(), key=lambda pair: (-len(pair[1]), pair[0])):
            counts = _learning_counts(rows)
            if counts["records"] < 10 or counts["jobs"] < 2 or counts["distinct_candidates"] < 3:
                continue
            item = {**dict(zip(labels, group)), **counts}
            if name in {"by_source", "by_policy_model"}:
                item["forecasts"] = _learning_scores(rows, scores)
            result.append(item)
            if len(result) == 6:
                break
        return result

    return {"scope": "Public categories and aggregate forward Paper Lab evidence from up to 4,000 records over 90 days.",
            "usage": "Samples can overlap or share market exposure. Use for research questions only; no policy or parameter tuning.",
            "minimum_display": {"cohort_records": 10, "cohort_jobs": 2, "cohort_candidates": 3,
                                "scored_forecasts": 10, "forecast_jobs": 3, "forecast_candidates": 5},
            "counts": _learning_counts(current), "forecasts": _learning_scores(current, scores),
            "by_source": summarize("by_source", ("source",)),
            "by_stage_disposition": summarize("by_stage_disposition", ("stage", "disposition")),
            "by_reason": summarize("by_reason", ("category", "reason")),
            "by_policy_model": summarize("by_policy_model", ("policy", "model"))}


def _close_bars(client, symbols, start, now):
    response = client.call("get_equity_historicals", {
        "symbols": symbols, "start_time": start.isoformat(), "interval": "day",
        "bounds": "regular", "adjustment_type": "split",
    })
    found = {}
    for series in response.get("results") or []:
        if not series or series.get("symbol") not in symbols:
            continue
        for bar in series.get("bars") or []:
            if not bar or bar.get("interpolated") or bar.get("session") not in ("reg", None, ""):
                continue
            try:
                day = _instant(bar["begins_at"]).date()
                close = regular_close(day)
                price = _price(bar["close_price"])
            except (KeyError, TypeError, ValueError):
                continue
            if close is not None:
                stamp = datetime.combine(day, close, EASTERN)
                key = (series["symbol"], _stamp(stamp))
                if stamp <= now:
                    found[key] = {"price": str(price), "as_of": _stamp(stamp)} if key not in found else None
    return found


def assess_due(journal, client, *, budget_seconds=45, forecast_only=False):
    """Assess exact quote forecasts first, then due regular bar horizons in bounded batches."""
    saved, missing = [], 0
    deadline = monotonic() + budget_seconds
    request_budget = getattr(client, "timeout", 0)
    live = {}
    benchmark = None
    benchmark_requested = False
    forecasts = journal.pending(forecasts=True, limit=32)
    remaining_forecasts = len(forecasts)
    for row in forecasts:
        if monotonic() + request_budget >= deadline:
            break
        remaining_forecasts -= 1
        ticker = row["ticker"]
        try:
            if ticker not in live:
                quote = fresh_quote(client, {"kind": "stock", "symbol": ticker})
                live[ticker] = {"price": midpoint(quote), "as_of": quote["as_of"]}
            if not benchmark_requested and monotonic() + request_budget < deadline:
                benchmark_requested = True
                try:
                    benchmark = benchmark_quote(client)
                except (ValueError, CodexMcpError):
                    benchmark = None
            target = _instant(row["target_at"])
            matched_benchmark = benchmark if benchmark and target <= _instant(benchmark["as_of"]) <= target + FORECAST_WINDOW else None
            observation = journal.observe(row["id"], "forecast", start=None, end=live[ticker], benchmark_end=matched_benchmark)
            saved.append({"decision_id": observation["decision_id"], "horizon": observation["horizon"]})
        except (ValueError, CodexMcpError):
            missing += 1
    now = _instant(journal.clock())
    if forecast_only:
        return {"assessments": saved, "unavailable": missing, "deferred_at_least": remaining_forecasts}
    missing_bars = []
    pending = journal.pending(limit=1200)
    remaining_bars = len(pending)
    symbols = list(dict.fromkeys(r["ticker"] for r in pending))[:216]
    for offset in range(0, len(symbols), 9):
        if monotonic() + request_budget >= deadline:
            break
        batch = symbols[offset:offset + 9]
        rows = [r for r in pending if r["ticker"] in batch]
        remaining_bars -= len(rows)
        start = min(_instant(r["start_at"]).astimezone(EASTERN).date() for r in rows)
        try:
            quotes = _close_bars(client, list(dict.fromkeys([*batch, "SPY"])), start, now)
        except CodexMcpError:
            missing_bars.extend(rows)
            continue
        outcomes = []
        for row in rows:
            first, target = row["start_at"], row["target_at"]
            ticker = row["ticker"]
            begin, end = quotes.get((ticker, first)), quotes.get((ticker, target))
            if begin and end:
                outcomes.append((row["id"], row["name"], begin, end, quotes.get(("SPY", first)), quotes.get(("SPY", target))))
            else:
                missing_bars.append(row)
        saved.extend({"decision_id": observation["decision_id"], "horizon": observation["horizon"]}
                     for observation in journal._observe_batch(outcomes))
    if missing_bars:
        journal.record_missing_bars(missing_bars)
    return {"assessments": saved, "unavailable": missing + len(missing_bars),
            "deferred_at_least": remaining_forecasts + remaining_bars}
