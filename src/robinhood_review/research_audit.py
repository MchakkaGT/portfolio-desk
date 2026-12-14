"""Read-only, cutoff-safe audit of research coverage and candidate rejection reasons.

Recorded AI pass reasons describe the analyst's judgment, not proof that an
opportunity was unattractive. Text annotations flag explicit evidence gaps for
review; they do not silently replace the original machine-readable decision.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from statistics import mean

from .evaluation import _rate_interval


ORIGINAL_CUTOFF = "2026-11-19T02:00:00+00:00"
VERSION = "research-coverage-audit-v2"
REGULAR_ID = re.compile(r"paper-\d{8}T\d{6}Z\Z")
EVENT_ID = re.compile(r"paper-event-\d{8}T\d{6}Z\Z")
GAP_PATTERNS = {
    "current_volume_unavailable": re.compile(
        r"(?:no|absent|missing|unavailable|unverified)\s+(?:current\s+|intraday\s+)*volume|"
        r"(?:current\s+intraday\s+|current\s+|intraday\s+)volume\s+(?:is\s+)?(?:absent|missing|unavailable)|"
        r"absent current volume confirmation|no current volume confirms", re.I),
    "option_pricing_unverified": re.compile(
        r"(?:no|absent|missing|unavailable|unverified)\s+(?:verified\s+|current\s+|executable\s+)*option\s+(?:pricing|premium|quotes?|costs?)|"
        r"option\s+(?:pricing|premium|quotes?|costs?)\s+(?:is\s+)?(?:absent|missing|unavailable|unverified)|"
        r"no[^.]{0,90}\bor verified option pricing", re.I),
    "source_access_limited": re.compile(r"rate.limit|retrieval.{0,30}(?:fail|limit)|(?:source|coverage|page).{0,20}inaccessible", re.I),
    "short_horizon_support_not_established": re.compile(
        r"(?:no|not|does not|cannot).{0,80}(?:short.term|short.horizon|near.term|three.session|five.day).{0,60}(?:edge|upside|return|forecast)|"
        r"(?:short.term|short.horizon|near.term).{0,50}(?:uncertain|unconfirmed|not established)", re.I),
}


def _instant(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Audit cutoffs require a timezone-aware timestamp.")
    return stamp.astimezone(timezone.utc)


def _stamp(value):
    return _instant(value).isoformat(timespec="microseconds")


def _read(path):
    # mode=ro is intentional: a typo must not create a new empty evidence DB.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def failure_code(message):
    """Classify durable technical evidence without emitting account/error text."""
    text = (message or "").casefold()
    if "local_budget" in text:
        return "local_research_budget"
    if "optional_budget" in text:
        return "optional_research_budget"
    if "scheduled_priority" in text:
        return "scheduled_capacity_reserved"
    if any(term in text for term in ("usage limit", "usage_limit", "insufficient_quota")):
        return "provider_usage_limit"
    if "usage_backoff" in text:
        return "provider_usage_backoff"
    if any(term in text for term in ("unauthorized", "authenticate", "authentication", "401", "login")):
        return "authentication"
    if any(term in text for term in ("timed out", "timeout", "time limit")):
        return "timeout"
    if any(term in text for term in ("429", "rate limit", "saturated", "backpressure")):
        return "rate_limit_or_backpressure"
    if any(term in text for term in ("mcp", "connection", "network", "disconnected")):
        return "connection_or_transport"
    if "schema" in text:
        return "research_output_schema"
    if any(term in text for term in ("keyerror", "typeerror", "valueerror", "traceback")):
        return "implementation_error"
    return "technical_cause_unknown"


def _kind(job_id, jobs):
    job = jobs.get(job_id)
    if job and job["workflow"] == "paper" and REGULAR_ID.fullmatch(job_id):
        return "regular"
    if job and job["workflow"] == "paper_event" and EVENT_ID.fullmatch(job_id):
        return "event"
    return "diagnostic_or_unverified"


def _context(row, job, logs, cutoff):
    matched = re.match(r"attempt:(\d+):", row["case_key"])
    attempt = int(matched[1]) if matched else None
    known = sorted((log for log in logs if _instant(log["at"]) <= cutoff), key=lambda log: (_instant(log["at"]), log["seq"]))
    failures = [log for log in known if log["attempt"] == attempt and log.get("detail")
                and log["state"] in {"failed", "retry_pending", "expired"}]
    error, origin = (failures[-1]["detail"], "job_log") if failures else (None, None)
    if (not error and job and job.get("error") and job.get("ended")
            and _instant(job["ended"]) <= cutoff and job.get("attempt") == attempt):
        error, origin = job["error"], "completed_job_state"
    state = known[-1]["state"] if known else None
    return {"attempt": attempt, "job_state_at_cutoff": state,
            "technical_cause": failure_code(error), "technical_evidence_source": origin}


def _summary(rows, pipeline, assessments):
    records = []
    for row in rows:
        data = json.loads(row["data"])
        evidence = data.get("evidence") or {}
        reasons = data.get("reasons") or []
        codes = [reason.get("code", "unknown") for reason in reasons]
        strategy = evidence.get("strategy")
        text = " ".join([str(evidence.get("rationale") or ""), *(str(reason.get("message") or "") for reason in reasons)])
        if row["disposition"] == "unavailable":
            category = "technical_unavailable" if row["technical_evidence_source"] else "unavailable_cause_unconfirmed"
        elif strategy == "pass":
            category = "data_limited_ai_pass" if set(codes) & {"missing_data", "stale_information"} else "investment_ai_pass"
        elif row["disposition"] == "accepted":
            category = "proposed_entry"
        elif row["disposition"] == "skipped":
            category = "skipped"
        else:
            category = "proposal_rejected_before_execution"
        forecast = data.get("forecast")
        scored = [item for item in assessments.get(row["id"], []) if item["horizon"] == "forecast"]
        records.append({"id": row["id"], "job_id": row["job_id"], "ticker": row["ticker"],
                        "recorded_at": row["recorded_at"], "attempt": row["attempt"],
                        "disposition": row["disposition"], "recorded_reason_codes": codes,
                        "audit_category": category,
                        "technical_cause": row["technical_cause"] if row["disposition"] == "unavailable" else None,
                        "technical_evidence_source": row["technical_evidence_source"],
                        "job_state_at_cutoff": row["job_state_at_cutoff"],
                        "data_gap_annotations": [code for code, pattern in GAP_PATTERNS.items() if pattern.search(text)],
                        "rationale": evidence.get("rationale"),
                        "analysis_version": evidence.get("analysis_version"), "policy": data.get("policy"),
                        "forecast_declared": isinstance(forecast, dict),
                        "confidence_recorded": isinstance(forecast, dict) and forecast.get("confidence") is not None,
                        "forecast_scored": bool(scored),
                        "market_observation_horizons": sorted({item["horizon"] for item in assessments.get(row["id"], [])
                                                               if item["horizon"] != "forecast"})})
    stages = Counter((row["stage"], row["disposition"]) for row in pipeline)
    stage_reasons = Counter((row["stage"], reason.get("code", "unknown"))
                           for row in pipeline for reason in json.loads(row["data"]).get("reasons", []))
    technical = [row for row in records if row["disposition"] == "unavailable"]
    return {
        "finalist_review_records": len(records), "jobs": len({row["job_id"] for row in records}),
        "unique_job_candidates": len({(row["job_id"], row["ticker"]) for row in records}),
        "unique_tickers": len({row["ticker"] for row in records}),
        "recorded_time_range": {"first": min((row["recorded_at"] for row in records), default=None),
                                "last": max((row["recorded_at"] for row in records), default=None)},
        "categories": dict(Counter(row["audit_category"] for row in records)),
        "recorded_reason_counts": dict(Counter(code for row in records for code in row["recorded_reason_codes"])),
        "technical_failure_candidate_counts": dict(Counter(row["technical_cause"] for row in technical)),
        "technical_failure_job_counts": dict(Counter(code for code, _ in
                                                      {(row["technical_cause"], row["job_id"]) for row in technical})),
        "data_gap_annotations": dict(Counter(code for row in records for code in row["data_gap_annotations"])),
        "forecast_coverage": {key: sum(row[key] for row in records)
                              for key in ("forecast_declared", "confidence_recorded", "forecast_scored")},
        "pipeline_stage_counts": [{"stage": stage, "disposition": disposition, "count": count}
                                  for (stage, disposition), count in sorted(stages.items())],
        "pipeline_reason_counts": [{"stage": stage, "reason": reason, "count": count}
                                   for (stage, reason), count in sorted(stage_reasons.items())],
        "execution_validator_records": sum(count for (stage, _), count in stages.items() if stage == "execution"),
        "reviews": records,
    }


def _reason_family(stage, disposition, codes):
    """Audit grouping only; retain original codes and do not infer causation."""
    codes = set(codes)
    if codes & {
        "research_dependency_unavailable", "optional_budget", "local_budget", "usage_backoff",
        "canonical_bar_conflict", "daily_limit", "scheduled_priority",
    }:
        return "technical_or_capacity"
    if codes & {"missing_data", "stale_information", "forecast_reference_unavailable", "incomplete_matched_history",
                "invalid_official_history", "latest_session_mismatch", "insufficient_comparable_history"}:
        return "evidence_or_history"
    if disposition == "unavailable":
        return "unavailable_cause_unconfirmed"
    if codes & {"cooldown", "duplicate", "pending", "too_late", "event_source_batch_limit", "below_research_priority"}:
        return "screening_or_orchestration"
    if disposition in {"accepted", "queued"} or codes & {
        "deep_research_shortlist", "research_inputs_available", "brief_saved", "accepted",
        "versioned_evidence_recorded", "event_window_open", "queued",
    }:
        return "progressed"
    if stage == "analyst" and codes & {"conflicting_evidence", "weak_signal", "risk"}:
        return "analyst_investment_judgment"
    if stage == "execution":
        return "execution_rule"
    if codes & {"event_window_unavailable", "below_price_or_liquidity_floor", "broker_calendar_mismatch"}:
        return "data_or_eligibility_rule"
    return "other_recorded_reason"


def _funnel(rows, jobs, logs, cutoff):
    """Count a candidate once per stage/job, even after retries or redelivery.

    Stages are overlapping observations, not one disjoint attrition waterfall.
    Non-candidate receipts are reported separately and never counted as stocks.
    """
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["stage"]].append(row)
    stages = {}
    for stage, raw in sorted(grouped.items()):
        candidate_rows = [row for row in raw if row["ticker"]]
        latest = {}
        for row in sorted(candidate_rows, key=lambda row: (_instant(row["recorded_at"]), row["id"])):
            latest[row["job_id"], row["ticker"]] = row
        attempts = {(row["job_id"], _context(row, jobs.get(row["job_id"]), logs[row["job_id"]], cutoff)["attempt"],
                     row["ticker"]) for row in candidate_rows}
        selected = list(latest.values())
        families, reasons, dispositions, causes = Counter(), Counter(), Counter(), Counter()
        samples = []
        for row in selected:
            data = json.loads(row["data"])
            codes = [reason.get("code", "unknown") for reason in data.get("reasons", [])]
            families[_reason_family(stage, row["disposition"], codes)] += 1
            reasons.update(set(codes))
            dispositions[row["disposition"]] += 1
            if row["disposition"] == "unavailable" and "research_dependency_unavailable" in codes:
                causes[_context(row, jobs.get(row["job_id"]), logs[row["job_id"]], cutoff)["technical_cause"]] += 1
            if len(samples) < 3:
                samples.append({"id": row["id"], "job_id": row["job_id"], "ticker": row["ticker"],
                                "recorded_at": row["recorded_at"], "disposition": row["disposition"],
                                "reason_codes": codes})
        stages[stage] = {
            "receipt_records": len(raw), "non_candidate_receipt_records": len(raw) - len(candidate_rows),
            "unique_jobs": len({row["job_id"] for row in candidate_rows}),
            "unique_job_candidates": len(selected), "unique_attempt_candidates": len(attempts),
            "unique_tickers": len({row["ticker"] for row in selected}),
            "latest_dispositions": dict(dispositions), "latest_reason_counts": dict(reasons),
            "latest_reason_families": dict(families), "samples": samples,
            "latest_dependency_failure_causes": dict(causes),
        }
    return {"counting": "Latest receipt per stage/job/ticker; attempt and raw receipt counts are separate. Stages overlap.",
            "stages": stages}


def _forecasts(rows, assessments, cutoff):
    forecasts, scored = [], []
    for row in rows:
        data = json.loads(row["data"])
        forecast = data.get("forecast")
        if not isinstance(forecast, dict):
            continue
        target = (data.get("horizons", {}).get("forecast") or {}).get("target_at")
        outcome = next((item for item in assessments[row["id"]] if item["horizon"] == "forecast"), None)
        observed = json.loads(outcome.get("data") or "{}") if outcome else None
        status = "scored" if outcome else "due_missing" if target and _instant(target) <= cutoff else (
            "pending" if target else "target_unknown")
        record = {"id": row["id"], "job_id": row["job_id"], "ticker": row["ticker"],
                  "recorded_at": row["recorded_at"], "target_at": target, "status": status,
                  "judgment_version": data.get("judgment_version") or (data.get("evidence") or {}).get("judgment_version"),
                  "disposition": row["disposition"], "forecast": forecast,
                  "outcome_recorded_at": outcome["recorded_at"] if outcome else None, "outcome": observed}
        forecasts.append(record)
        if observed:
            scored.append(record)
    directions = [row["outcome"]["direction_correct"] for row in scored
                  if isinstance(row["outcome"].get("direction_correct"), bool)]

    def average(key, records=scored):
        values = [row["outcome"][key] for row in records
                  if isinstance(row["outcome"].get(key), (int, float)) and not isinstance(row["outcome"][key], bool)]
        return {"sample_count": len(values), "mean": mean(values) if values else None}

    intervals = [row["outcome"]["return_interval_covered"] for row in scored
                 if isinstance(row["outcome"].get("return_interval_covered"), bool)]
    grouped = defaultdict(list)
    for row in forecasts:
        grouped[row["judgment_version"] or "unknown"].append(row)
    versions = {}
    for version, records in sorted(grouped.items()):
        outcomes = [row for row in records if row["outcome"]]
        correct = [row["outcome"]["direction_correct"] for row in outcomes
                   if isinstance(row["outcome"].get("direction_correct"), bool)]
        versions[version] = {"declared_records": len(records), "statuses": dict(Counter(row["status"] for row in records)),
                             "direction_sample_count": len(correct), "direction_correct": sum(correct),
                             "direction_accuracy": mean(correct) if correct else None,
                             "direction_wilson_interval_95": _rate_interval(sum(correct), len(correct)),
                             "mean_absolute_return_error_pp": average("absolute_return_error_pp", outcomes),
                             "mean_absolute_magnitude_error_pp": average("absolute_magnitude_error_pp", outcomes),
                             "up_probability_brier": average("up_probability_brier", outcomes)}
    return {
        "declared_records": len(forecasts),
        "unique_job_candidates": len({(row["job_id"], row["ticker"]) for row in forecasts}),
        "unique_tickers": len({row["ticker"] for row in forecasts}),
        "statuses": dict(Counter(row["status"] for row in forecasts)),
        "scored_decision_dates": len({row["recorded_at"][:10] for row in scored}),
        "direction": {"sample_count": len(directions), "correct": sum(directions),
                      "accuracy": mean(directions) if directions else None,
                      "wilson_interval_95": _rate_interval(sum(directions), len(directions))},
        "mean_absolute_return_error_pp": average("absolute_return_error_pp"),
        "mean_absolute_magnitude_error_pp": average("absolute_magnitude_error_pp"),
        "up_probability_brier": average("up_probability_brier"),
        "return_interval_coverage": {"sample_count": len(intervals), "covered": sum(intervals),
                                     "fraction": mean(intervals) if intervals else None},
        "return_interval_score_pp": average("return_interval_score_pp"),
        "by_judgment_version": versions,
        "market_return_pct": average("market_return_pct"),
        "benchmark_return_pct": average("benchmark_return_pct"),
        "interpretation": "Underlying forecast scores, including passes; these are not simulated trades or realized P&L. Repeated stocks and dates are dependent; Wilson interval assumes independent observations.",
        "records": forecasts,
    }


def _observation_coverage(rows, assessments, cutoff):
    counts = defaultdict(Counter)
    for row in rows:
        data = json.loads(row["data"])
        for name, horizon in (data.get("horizons") or {}).items():
            if name == "forecast":
                continue
            target = horizon.get("target_at")
            observed = any(item["horizon"] == name for item in assessments[row["id"]])
            state = "observed" if observed else "due_missing" if target and _instant(target) <= cutoff else (
                "pending" if target else "target_unknown")
            counts[name][state] += 1
    return {"horizons": {name: dict(values) for name, values in counts.items()},
            "interpretation": "One/five-session observation labels are not original forecasts at those horizons. No ten-session observation or prediction is inferred; the stock strategy's recorded trade horizon remains unchanged."}


def _paired_coverage(path, cutoff):
    if path is None or not Path(path).exists():
        return {"available": False}
    with closing(_read(path)) as db:
        cases = [dict(row) for row in db.execute("SELECT id,captured_at FROM cases WHERE julianday(captured_at)<=julianday(?)",
                                               (_stamp(cutoff),))]
        ids = {row["id"] for row in cases}
        events = [dict(row) for row in db.execute("SELECT case_id,event_key,data FROM events WHERE julianday(recorded_at)<=julianday(?)",
                                                (_stamp(cutoff),)) if row["case_id"] in ids]
    admissions, reasons, keys = Counter(), Counter(), Counter()
    for event in events:
        keys[event["event_key"]] += 1
        if event["event_key"] == "admission":
            data = json.loads(event["data"])
            admissions[data.get("status", "unknown")] += 1
            if data.get("reason"):
                reasons[data["reason"]] += 1
    return {"available": True, "archived_cases": len(cases), "admission_statuses": dict(admissions),
            "admission_reasons": dict(reasons), "completed_pairs": keys["pair_completed"],
            "recorded_arm_starts": sum(n for key, n in keys.items() if key.endswith(":started")),
            "recorded_arm_completions": sum(n for key, n in keys.items() if key.endswith(":completed")),
            "interpretation": "Archived features alone are not completed old/new AI comparisons. Missing model arms or outcomes cannot establish an analysis upgrade's superiority."}


def _ledger(path, cutoff):
    if path is None or not Path(path).exists():
        return {"available": False}
    with closing(_read(path)) as db:
        initial = db.execute("SELECT initial_cash FROM settings WHERE id=1").fetchone()
        predictions = db.execute("SELECT COUNT(*) FROM predictions WHERE julianday(created_at)<=julianday(?)",
                                 (_stamp(cutoff),)).fetchone()[0]
        events = {row["kind"]: row["n"] for row in db.execute(
            "SELECT kind,COUNT(*) AS n FROM events WHERE julianday(created_at)<=julianday(?) GROUP BY kind",
            (_stamp(cutoff),))}
    return {"available": True, "initial_virtual_cash": initial[0] if initial else None,
            "prediction_records": predictions, "event_counts": events,
            "opened_positions": events.get("open", 0), "closed_positions": events.get("close", 0),
            "interpretation": "Authoritative local virtual ledger only. No reconstructed or shadow trades are included."}


def audit(decisions_path, jobs_path, *, as_of, original_cutoff=ORIGINAL_CUTOFF, ledger_path=None, experiments_path=None):
    """Audit durable evidence as it was known by a cutoff, with diagnostics separate."""
    cutoff, original = _instant(as_of), _instant(original_cutoff)
    with closing(_read(jobs_path)) as db:
        jobs = {row["id"]: dict(row) for row in db.execute("SELECT * FROM jobs WHERE julianday(scheduled)<=julianday(?)", (_stamp(cutoff),))}
        logs = defaultdict(list)
        for row in db.execute("SELECT * FROM job_log WHERE julianday(at)<=julianday(?)", (_stamp(cutoff),)):
            logs[row["id"]].append(dict(row))
    with closing(_read(decisions_path)) as db:
        pipeline = [dict(row) for row in db.execute("SELECT * FROM decisions WHERE julianday(recorded_at)<=julianday(?) ORDER BY id", (_stamp(cutoff),))]
        assessments = defaultdict(list)
        for row in db.execute("SELECT * FROM assessments WHERE julianday(recorded_at)<=julianday(?)", (_stamp(cutoff),)):
            assessments[row["decision_id"]].append(dict(row))
    groups = defaultdict(list)
    for row in pipeline:
        if row["stage"] != "analyst":
            continue
        kind = _kind(row["job_id"], jobs)
        group = ("original_regular" if _instant(row["recorded_at"]) <= original else "newer_regular") if kind == "regular" else (
            "production_events" if kind == "event" else "diagnostic_or_unverified")
        groups[group].append({**row, **_context(row, jobs.get(row["job_id"]), logs[row["job_id"]], cutoff)})
    summaries = {}
    for name in ("original_regular", "newer_regular", "production_events", "diagnostic_or_unverified"):
        rows = groups[name]
        ids = {row["job_id"] for row in rows}
        summaries[name] = _summary(rows, [row for row in pipeline if row["job_id"] in ids], assessments)
    production = [row for row in pipeline if _kind(row["job_id"], jobs) in {"regular", "event"}]
    production_ids = {job_id for job_id in jobs if _kind(job_id, jobs) in {"regular", "event"}}
    job_states = Counter()
    for job_id in production_ids:
        known = sorted(logs[job_id], key=lambda row: (_instant(row["at"]), row["seq"]))
        if known:
            state = known[-1]["state"]
        else:
            job = jobs[job_id]
            state = job.get("state", "unknown") if job.get("ended") and _instant(job["ended"]) <= cutoff else "unknown"
        job_states[jobs[job_id]["workflow"], state] += 1
    return {"version": VERSION, "as_of": _stamp(cutoff), "original_regular_cutoff": _stamp(original),
            "read_only": True, "cohorts": summaries,
            "production_jobs": {"unique_jobs": len(production_ids),
                                "without_candidate_receipts": len(production_ids - {row["job_id"] for row in production if row["ticker"]}),
                                "states_at_cutoff": [{"workflow": flow, "state": state, "count": count}
                                                     for (flow, state), count in sorted(job_states.items())]},
            "production_funnel": _funnel(production, jobs, logs, cutoff),
            "all_saved_funnel": _funnel(pipeline, jobs, logs, cutoff),
            "production_forecasts": _forecasts([row for row in production if row["stage"] == "analyst"], assessments, cutoff),
            "production_analyst_observations": _observation_coverage([row for row in production if row["stage"] == "analyst"], assessments, cutoff),
            "forward_ai_comparison": _paired_coverage(experiments_path, cutoff),
            "virtual_ledger": _ledger(ledger_path, cutoff),
            "limitations": [
                "An investment_ai_pass is the recorded model judgment, not a verified correct rejection.",
                "Data-gap annotations use explicit rationale text and can overlap investment reasons; they are not causal attribution.",
                "Repeated ticker reviews and retries are not independent samples; record and unique-candidate counts are separate.",
                "Original forecasts cannot be reconstructed where none were declared. Missing labels stay unknown.",
                "No execution receipts means this cohort cannot establish that deterministic risk gates were too restrictive.",
                "AI passes are not a controlled old-versus-new comparison, and model/policy versions may be missing in older records.",
                "Expected-return claims in rationales remain model judgments; no expected-return gate is inferred without a recorded execution rejection.",
                "All-saved stages include other workflows and diagnostics. Only verified scheduled Paper Lab job IDs enter the production funnel.",
            ]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--original-cutoff", default=ORIGINAL_CUTOFF)
    args = parser.parse_args(argv)
    try:
        report = audit(args.data_dir / "paper-decisions.sqlite3", args.data_dir / "automation.sqlite3",
                       as_of=args.as_of, original_cutoff=args.original_cutoff,
                       ledger_path=args.data_dir / "paper.sqlite3", experiments_path=args.data_dir / "forward-experiments.sqlite3")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"Research audit unavailable: {exc}\n")
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
