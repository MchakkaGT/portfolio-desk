"""Read-only review of frozen AI judgments and explicitly modeled shadow alternatives.

Never reconstructs an original AI forecast, places an order, or writes a ledger.
Later bars are outcome evidence only. An OHLCV open is a proxy, not an executable ask.
"""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import sqlite3

from .market_sessions import EASTERN, regular_close
from .paired_evaluation import compare


VERSION = "frozen-judgment-review-v1"
SPECIFICATION = {
    "version": VERSION,
    "selection": "Every completed recorded analyst assessment in the requested interval; no winner selection.",
    "current": "Recorded AI action and original forecast; absent original predictions remain absent.",
    "quantitative_control": "Market shares only, at least two daily directional signals including a bullish signal, and frozen legacy expected gross return above 0.25% and assumed round-trip costs.",
    "entry": "First observed regular five-minute bar starting strictly after completed assessment, within 15 minutes; modeled open plus costs, never the earlier reference or previous close.",
    "exit": "Bar open at the original exact planned horizon; missing bars remain unknown.",
    "risk": {"initial_cash": 30000, "max_debit": 500, "max_symbol_pct": 2, "max_positions": 3,
             "max_new_attempts_per_run": 1, "max_reference_drift_pct": 1},
    "costs": {"half_spread_bps": 10, "slippage_bps": 5, "stress_half_spread_bps": 25},
    "limitations": [
        "This is an exploratory frozen-rule ablation, not a replay of an old AI or a pristine historical holdout.",
        "A bar open is not evidence of bid/ask, liquidity, depth or an obtainable fill. Actual execution remains unverified.",
        "Options and earnings-event cases are reviewed but excluded from stock portfolio comparisons.",
        "Stops and targets, historical option pricing, dividends, fees and borrow are not reconstructed.",
        "Partial marks are not completed outcomes or trade profit. Repeated stocks and decision days are dependent.",
        "No policy is trained or promoted; two volatile dates cannot establish a durable edge.",
    ],
}


def _at(value):
    value = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("Review timestamps require a timezone.")
    return value.astimezone(timezone.utc)


def _read(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _number(raw):
    try:
        result = float(raw)
        return result if isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _bar(db, ticker, *, start, end=None, as_of, exact=False, last=False):
    comparator = "=" if exact else ">="
    sql = (f"SELECT * FROM intraday_bars WHERE ticker=? AND start_at{comparator}? "
           "AND market_session='regular' AND julianday(observed_at)<=julianday(?) "
           "AND julianday(completed_at)<=julianday(?)")
    args = [ticker, _at(start).isoformat(timespec="microseconds"), as_of.isoformat(), as_of.isoformat()]
    if end is not None:
        sql += " AND julianday(start_at)<=julianday(?)"
        args.append(_at(end).isoformat())
    sql += " ORDER BY start_at " + ("DESC" if last else "ASC") + " LIMIT 1"
    row = db.execute(sql, args).fetchone()
    return dict(row) if row else None


def _change(end, start):
    return (float(end) / float(start) - 1) * 100


def _shadow(row, *, round_trip_cost_pct):
    signals = list((row.get("technicals", {}).get("signals") or {}).values())
    directional = [s for s in signals if s in {"bullish", "bearish"}]
    supported = len(directional) >= 2 and "bullish" in directional
    gross = _number(row.get("investment_evidence", {}).get("baseline", {}).get("weighted_gross_move_pct"))
    eligible = row.get("trade_kind") == "market" and "shares" in row.get("allowed_strategies", [])
    buy = eligible and supported and gross is not None and gross > max(.25, round_trip_cost_pct)
    return {"status": "evaluated" if gross is not None else "unavailable", "action": "buy" if buy else "pass",
            "direction": "up" if gross is not None and gross > .25 else "down" if gross is not None and gross < -.25 else "flat",
            "expected_return_pct": gross, "confidence": None,
            "daily_technical_support": supported, "daily_all_bearish": len(directional) >= 2 and all(s == "bearish" for s in directional),
            "eligible_market_shares": eligible}


def freeze_controls(row):
    """Archive a versioned control before outcomes, without authorizing entries."""
    return {"version": VERSION,
            "specification_sha256": sha256(json.dumps(SPECIFICATION, sort_keys=True).encode()).hexdigest(),
            "quantitative": _shadow(row, round_trip_cost_pct=.3), "cash": {"action": "pass"}}


def review(directory, *, since, until, as_of, allowed_job_ids=None, allocation_cash_pct=None):
    directory = Path(directory)
    since, until, cutoff = map(_at, (since, until, as_of))
    if not since < until <= cutoff:
        raise ValueError("Require since < until <= as_of.")
    with closing(_read(directory / "forward-experiments.sqlite3")) as db:
        packets = {}
        for row in db.execute("SELECT data FROM cases WHERE julianday(captured_at)<=julianday(?) ORDER BY captured_at", (until.isoformat(),)):
            packet = json.loads(row[0])
            packets.setdefault((packet["source_job_id"], packet["ticker"]), []).append(packet)
    with closing(_read(directory / "paper-decisions.sqlite3")) as db:
        decisions = [dict(row) for row in db.execute("SELECT * FROM decisions WHERE stage='analyst' AND "
            "julianday(recorded_at)>=julianday(?) AND julianday(recorded_at)<julianday(?) ORDER BY recorded_at,id",
            (since.isoformat(), until.isoformat()))]
    if allowed_job_ids is not None:
        allowed_job_ids = set(allowed_job_ids)
        decisions = [row for row in decisions if row["job_id"] in allowed_job_ids]
    records, opportunities = [], []
    with closing(_read(directory / "intraday.sqlite3")) as db:
        for priority, original in enumerate(decisions):
            data = json.loads(original["data"])
            decided = _at(original["recorded_at"])
            record = {k: original[k] for k in ("id", "job_id", "ticker", "recorded_at", "disposition")}
            record.update(original_forecast=data.get("forecast"), reason_codes=[r["code"] for r in data["reasons"]],
                          rationale=data.get("evidence", {}).get("rationale"), feature_status="unavailable",
                          exact_historical_execution="unverified", outcome_status="unavailable")
            # Omissions/failures are coverage failures, never completed investment passes.
            if original["disposition"] in {"unavailable", "skipped"}:
                record["feature_status"] = "assessment_not_completed"
                records.append(record)
                continue
            known = [p for p in packets.get((original["job_id"], original["ticker"]), []) if _at(p["captured_at"]) <= decided]
            if not known:
                records.append(record)
                continue
            packet = known[-1]
            row = packet["input"]
            reference = row.get("forecast_reference")
            horizon = _at(row["forecast_horizon"])
            controls = packet.get("deterministic_shadow_controls")
            record.update(feature_status="frozen_preassessment", captured_at=packet["captured_at"],
                          forecast_horizon=horizon.isoformat(), reference=reference,
                          source_packet_sha256=sha256(json.dumps(packet, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                          shadow=(controls["quantitative"] if controls else _shadow(row, round_trip_cost_pct=.3)),
                          shadow_decision_origin="archived_before_outcome" if controls else "retrospective_frozen_rule_ablation")
            if reference and _at(reference["as_of"]) > _at(packet["captured_at"]):
                raise ValueError("Frozen reference occurs after packet capture.")
            day = decided.astimezone(EASTERN).date()
            opened = datetime.combine(day, time(9, 30), EASTERN)
            opening = _bar(db, original["ticker"], start=opened, exact=True, as_of=cutoff)
            previous = row.get("previous_session_reference") or {}
            if opening and previous.get("price") and _at(opening["start_at"]) <= decided:
                record["opening_gap_pct"] = _change(opening["open"], previous["price"])
            # Never use a bar that started before the completed reasoning.
            boundary = decided.replace(second=0, microsecond=0) + timedelta(minutes=5-decided.minute % 5)
            entry = _bar(db, original["ticker"], start=boundary, end=decided+timedelta(minutes=15), as_of=cutoff)
            if entry:
                exit_bar = _bar(db, original["ticker"], start=horizon, exact=True, as_of=cutoff)
                last = _bar(db, original["ticker"], start=entry["start_at"], end=min(horizon, cutoff), as_of=cutoff, last=True)
                record["entry_proxy"] = {"at": entry["start_at"], "open": float(entry["open"]), "observed_at": entry["observed_at"]}
                end = exit_bar or last
                if end:
                    price = end["open"] if exit_bar else end["close"]
                    record.update(outcome_status="matured_bar_proxy" if exit_bar else "partial_mark" if cutoff < horizon else "missing_horizon_bar",
                                  mark={"at": end["start_at"] if exit_bar else end["completed_at"], "price": float(price)},
                                  indicative_gross_return_pct=_change(price, entry["open"]),
                                  indicative_net_return_pct=(_change(float(price)*.9985, float(entry["open"])*1.0015)))
                if reference and record["shadow"]["eligible_market_shares"]:
                    current = data.get("forecast") or {}
                    proposed = data.get("evidence", {}).get("strategy") == "shares" and original["disposition"] == "accepted"
                    opportunity = {"id": str(original["id"]), "ticker": original["ticker"], "batch_id": original["job_id"],
                        "prediction_at": decided.isoformat(), "features_as_of": packet["captured_at"], "priority": priority,
                        "reference_price": float(reference["price"]), "horizon_sessions": 3,
                        "arms": {"baseline": {"status": "evaluated", "action": "buy" if proposed else "pass",
                                               "direction": current.get("direction"), "expected_return_pct": current.get("expected_return_pct"),
                                               "confidence": current.get("confidence")}, "enhanced": record["shadow"]}}
                    if exit_bar:
                        spy_entry = _bar(db, "SPY", start=entry["start_at"], exact=True, as_of=cutoff)
                        spy_exit = _bar(db, "SPY", start=horizon, exact=True, as_of=cutoff)
                        opportunity["outcome"] = {"entry_at": entry["start_at"], "exit_at": exit_bar["start_at"],
                            "label_available_at": max(exit_bar["observed_at"], entry["observed_at"]),
                            "entry_open": float(entry["open"]), "exit_open": float(exit_bar["open"]),
                            "benchmark_entry_open": float(spy_entry["open"]) if spy_entry else None,
                            "benchmark_exit_open": float(spy_exit["open"]) if spy_exit else None}
                    opportunities.append(opportunity)
            records.append(record)
    comparisons = {}
    for spread in (10, 25):
        comparisons[str(spread)] = compare(opportunities, as_of=cutoff.isoformat(),
            validation_start=(since-timedelta(seconds=2)).isoformat(),
            test_start=(since-timedelta(seconds=1)).isoformat(), half_spread_bps=spread,
            allocation_cash_pct=allocation_cash_pct)
        comparisons[str(spread)]["arm_labels"] = {"baseline": "recorded_current_AI", "enhanced": "frozen_quantitative_control"}
        comparisons[str(spread)]["execution"]["entry"] = SPECIFICATION["entry"]
        comparisons[str(spread)]["execution"]["exit"] = SPECIFICATION["exit"]
    specification = {**SPECIFICATION}
    if allowed_job_ids is not None:
        specification["selection"] += " Restricted to explicitly supplied production job IDs."
    if allocation_cash_pct is not None:
        specification["version"] = "frozen-judgment-review-cash10-v1"
        specification["risk"] = {"initial_cash": 30000, "allocation_cash_pct": 10, "max_positions": 3,
                                 "max_new_attempts_per_run": 1, "max_reference_drift_pct": 1,
                                 "basis": "Predeclared hypothetical sensitivity: 10% of available virtual cash, without legacy $500/2% caps. Not a production sizing mandate or actual fill replay."}
    return {"version": specification["version"], "read_only": True, "since": since.isoformat(), "until": until.isoformat(), "as_of": cutoff.isoformat(),
        "specification": specification, "specification_sha256": sha256(json.dumps(specification, sort_keys=True).encode()).hexdigest(),
        "counts": {"assessments": len(records), "tickers": len({r['ticker'] for r in records}),
            "decision_days": len({r['recorded_at'][:10] for r in records}),
            "original_forecasts": sum(r["original_forecast"] is not None for r in records),
            "reasons": dict(Counter(c for r in records for c in r['reason_codes'])),
            "outcomes": dict(Counter(r["outcome_status"] for r in records)),
            "all_daily_signals_bearish": sum(r.get("shadow", {}).get("daily_all_bearish", False) for r in records),
            "quantitative_control_buys_before_execution_guards": sum(r.get("shadow", {}).get("action") == "buy" for r in records)},
        "forecast_accuracy": {"status": "original_forecasts_require_declared_horizon_scores" if any(r["original_forecast"] for r in records)
                              else "unknown_without_original_forecast", "retrospective_forecasts_created": 0},
        "shadow_comparisons": comparisons, "records": records}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--as-of", required=True)
    args = parser.parse_args(argv)
    print(json.dumps(review(args.data_dir, since=args.since, until=args.until, as_of=args.as_of), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
