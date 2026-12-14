"""Read-only, matched stock-price proxies for frozen two-arm research experiments.

This module never creates an order, accesses a broker or changes a paper ledger.
Archived five-minute opens are evaluation proxies, not executable bid/ask quotes.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
import sqlite3
import stat

from .judgment_review import _bar
from .market_sessions import EASTERN, in_regular_session, regular_close
from .paired_evaluation import compare


VERSION = "bull-bear-price-proxy-v1"
ARMS = ("baseline", "enhanced")
PROTOCOL = {
    "initial_virtual_cash": 30000, "allocation_cash_pct": 10, "maximum_positions": 3,
    "maximum_entry_attempts_per_source_job": 1, "horizon_sessions": 3,
    "normal_half_spread_bps": 10, "stress_half_spread_bps": 25, "slippage_bps_per_side": 5,
    "entry": "Exact next regular five-minute bar strictly after BOTH completed decisions; within 15 minutes.",
    "exit": "Exact original frozen forecast horizon on the third later exchange session.",
    "sizing": "Predeclared hypothetical 10% of available virtual cash for both arms and always-buy; not production sizing.",
}
FROZEN_RISK = {"shadow_cash_allocation_pct": PROTOCOL["allocation_cash_pct"],
               "maximum_positions": PROTOCOL["maximum_positions"],
               "slippage_bps_per_side": PROTOCOL["slippage_bps_per_side"],
               "half_spread_bps_per_side": PROTOCOL["normal_half_spread_bps"],
               "stress_half_spread_bps_per_side": PROTOCOL["stress_half_spread_bps"],
               "instrument": "regular-session long shares"}


def _at(raw):
    stamp = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Performance timestamps must include a time zone.")
    return stamp.astimezone(timezone.utc)


def _number(raw):
    if isinstance(raw, bool):
        raise ValueError("A finite number is required.")
    value = float(raw)
    if not isfinite(value):
        raise ValueError("A finite number is required.")
    return value


def _third_session(day):
    count = 0
    for _ in range(20):
        day += timedelta(days=1)
        if regular_close(day):
            count += 1
            if count == 3:
                return day
    raise ValueError("The verified calendar does not cover the horizon.")


def _archive_path(directory):
    # Keep this report independent of the ledger/execution modules that expose
    # the same host-path restriction. Check before resolving any link.
    archive = Path(directory).absolute() / "intraday.sqlite3"
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = archive.with_name(archive.name + suffix)
        for entry in (*reversed(path.parents), path):
            try:
                info = entry.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("The performance archive path contains a link or reparse point.")
    return archive


def _decision(raw, ticker, allowed):
    output = raw["output"]
    if output["ticker"] != ticker or output["strategy"] not in allowed:
        raise ValueError("The arm does not match the frozen instrument or strategies.")
    if output["strategy"] not in {"shares", "pass"}:
        return None
    expected, confidence = (_number(output[key]) for key in ("expected_underlying_pct", "confidence"))
    direction = "up" if expected > .25 else "down" if expected < -.25 else "flat"
    if output.get("direction") != direction or expected <= -100 or not 0 <= confidence <= 1:
        raise ValueError("The arm's direction, magnitude or confidence is invalid.")
    return {"status": "evaluated", "action": "buy" if output["strategy"] == "shares" else "pass",
            "direction": direction, "expected_return_pct": expected, "confidence": confidence}


def _observed_bar(db, ticker, start, cutoff):
    row = _bar(db, ticker, start=start, exact=True, as_of=cutoff)
    if row is None:
        return None
    began, completed, observed = map(_at, (row["start_at"], row["completed_at"], row["observed_at"]))
    if (began != start or completed != start + timedelta(minutes=5)
            or not completed <= observed <= cutoff or not in_regular_session(began)):
        return None
    if row.get("recorded_at") and not observed <= _at(row["recorded_at"]) <= cutoff:
        return None
    if min(_number(row["open"]), _number(row["close"])) <= 0:
        return None
    return row


def _daily_marks(db, ticker, entry, exit_at, cutoff):
    marks, day = [], entry.astimezone(EASTERN).date()
    while day <= exit_at.astimezone(EASTERN).date():
        close = regular_close(day)
        at = datetime.combine(day, close, EASTERN).astimezone(timezone.utc) if close else None
        if at and entry < at < exit_at and at <= cutoff:
            start = at - timedelta(minutes=5)
            stock, spy = (_observed_bar(db, symbol, start, cutoff) for symbol in (ticker, "SPY"))
            if stock and spy:
                marks.append({"at": at.isoformat(), "close": _number(stock["close"]),
                              "benchmark_close": _number(spy["close"]),
                              "label_available_at": max(_at(bar[key]) for bar in (stock, spy)
                                  for key in ("observed_at", "completed_at", "recorded_at") if bar.get(key)).isoformat()})
        day += timedelta(days=1)
    return marks


def performance(directory, records, *, as_of):
    """Evaluate supplied immutable arm receipts without running or repairing them.

    Each record has case_id, packet (the full frozen packet), and arms mapping
    baseline/enhanced to output, finished_at and forecast={status:'recorded'}.
    Partial arms, unavailable bars and unsupported instruments remain explicit.
    No historical forecast, price, missing arm or transaction is fabricated.
    """
    cutoff = _at(as_of)
    archive = _archive_path(directory)
    db = None
    try:
        db = sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        archive_available = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intraday_bars'").fetchone())
    except sqlite3.Error:
        if db is not None:
            db.close()
        db, archive_available = None, False
    opportunities, cases, seen = [], [], set()
    try:
        for raw in records:
            identity = raw.get("case_id")
            if not isinstance(identity, str) or not identity or identity in seen:
                raise ValueError("Every performance record needs a unique nonempty case_id.")
            seen.add(identity)
            case = {"case_id": identity, "status": "invalid_input"}
            cases.append(case)
            try:
                packet, arms = raw["packet"], raw.get("arms") or {}
                row, captured = packet["input"], _at(packet["captured_at"])
                ticker, horizon = row["ticker"], _at(row["forecast_horizon"])
                case["ticker"] = ticker
                case["forecast_horizon"] = horizon.isoformat()
                risk = packet.get("risk_constraints") or {}
                if (risk.keys() != FROZEN_RISK.keys() or risk["instrument"] != FROZEN_RISK["instrument"]
                        or any(_number(risk[key]) != expected for key, expected in FROZEN_RISK.items() if key != "instrument")):
                    case["status"] = "incompatible_frozen_risk_protocol"
                    continue
                if row.get("trade_kind") != "market" or "shares" not in row["allowed_strategies"]:
                    case["status"] = "unsupported_instrument_or_event"
                    continue
                if (not in_regular_session(captured) or not in_regular_session(horizon)
                        or horizon.astimezone(EASTERN).date() != _third_session(captured.astimezone(EASTERN).date())):
                    case["status"] = "unsupported_session_or_horizon"
                    continue
                if not all(arm in arms and arms[arm].get("forecast", {}).get("status") == "recorded" for arm in ARMS):
                    case["status"] = "incomplete_or_unscorable_pair"
                    continue
                finishes = [_at(arms[arm]["finished_at"]) for arm in ARMS]
                if min(finishes) < captured or max(finishes) > cutoff:
                    case["status"] = "decision_timing_unavailable"
                    continue
                reference, benchmark = row["forecast_reference"], packet["benchmark"]
                for quote in (reference, benchmark):
                    if _number(quote["price"]) <= 0 or not timedelta(0) <= captured - _at(quote["as_of"]) <= timedelta(seconds=120):
                        raise ValueError("Frozen common references are invalid or stale.")
                decisions = {arm: _decision(arms[arm], ticker, row["allowed_strategies"]) for arm in ARMS}
                if any(value is None for value in decisions.values()):
                    case["status"] = "unsupported_option_decision"
                    continue
                finished = max(finishes)
                entry = finished.replace(second=0, microsecond=0) + timedelta(minutes=5 - finished.minute % 5)
                case["both_finished_at"] = finished.isoformat()
                case["entry_proxy_at"] = entry.isoformat()
                if (not in_regular_session(entry) or entry >= horizon or entry - min(finishes) > timedelta(minutes=15)
                        or entry.astimezone(EASTERN).date() != captured.astimezone(EASTERN).date()):
                    case["status"] = "shared_entry_window_unavailable"
                    continue
                if not archive_available:
                    case["status"] = "intraday_archive_unavailable"
                    continue
                stock_entry, spy_entry = (_observed_bar(db, symbol, entry, cutoff) for symbol in (ticker, "SPY"))
                if not stock_entry or not spy_entry:
                    case["status"] = "pending_entry_bar" if entry + timedelta(minutes=5) > cutoff else (
                        "missing_stock_entry_bar" if not stock_entry else "missing_spy_entry_bar")
                    continue
                case["entry_bar_observed_at"] = stock_entry["observed_at"]
                case["entry_proxy"] = {"at": entry.isoformat(), "stock_open": _number(stock_entry["open"]),
                                       "spy_open": _number(spy_entry["open"]),
                                       "stock_observed_at": stock_entry["observed_at"],
                                       "spy_observed_at": spy_entry["observed_at"]}
                case["frozen_reference"] = {"price": _number(reference["price"]), "as_of": reference["as_of"]}
                opportunity = {"id": identity, "ticker": ticker, "batch_id": packet.get("source_job_id") or identity,
                               "features_as_of": captured.isoformat(), "prediction_at": finished.isoformat(),
                               "reference_price": _number(reference["price"]), "horizon_sessions": 3, "arms": decisions}
                opportunities.append(opportunity)
                if horizon + timedelta(minutes=5) > cutoff:
                    case["status"] = "pending_horizon"
                    continue
                stock_exit, spy_exit = (_observed_bar(db, symbol, horizon, cutoff) for symbol in (ticker, "SPY"))
                if not stock_exit or not spy_exit:
                    case["status"] = "missing_stock_horizon_bar" if not stock_exit else "missing_spy_horizon_bar"
                    continue
                available = max(_at(bar[key]) for bar in (stock_entry, spy_entry, stock_exit, spy_exit)
                                for key in ("observed_at", "completed_at", "recorded_at") if bar.get(key))
                marks = _daily_marks(db, ticker, entry, horizon, cutoff)
                available = max([available, *(_at(mark["label_available_at"]) for mark in marks)])
                opportunity["outcome"] = {"entry_at": entry.isoformat(), "exit_at": horizon.isoformat(),
                    "label_available_at": available.isoformat(), "entry_open": _number(stock_entry["open"]),
                    "exit_open": _number(stock_exit["open"]), "benchmark_entry_open": _number(spy_entry["open"]),
                    "benchmark_exit_open": _number(spy_exit["open"]),
                    "daily_marks": marks}
                case.update(status="matured_matched_bar_proxy", daily_marks=len(opportunity["outcome"]["daily_marks"]),
                            outcome_available_at=available.isoformat(),
                            exit_proxy={"at": horizon.isoformat(), "stock_open": _number(stock_exit["open"]),
                                        "spy_open": _number(spy_exit["open"]),
                                        "stock_observed_at": stock_exit["observed_at"],
                                        "spy_observed_at": spy_exit["observed_at"]})
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, sqlite3.Error) as exc:
                case["status"] = "archive_read_unavailable" if isinstance(exc, sqlite3.Error) else "invalid_input_or_bar"
                if opportunities and opportunities[-1]["id"] == identity:
                    opportunities.pop()
    finally:
        if db is not None:
            db.close()
    start = min((_at(row["prediction_at"]) for row in opportunities), default=cutoff)
    comparisons = {}
    for label in ("normal", "stress"):
        comparisons[label] = compare(opportunities, as_of=cutoff.isoformat(),
            validation_start=(start - timedelta(seconds=2)).isoformat(),
            test_start=(start - timedelta(seconds=1)).isoformat(), initial_cash=PROTOCOL["initial_virtual_cash"],
            allocation_cash_pct=PROTOCOL["allocation_cash_pct"], max_positions=PROTOCOL["maximum_positions"],
            half_spread_bps=PROTOCOL[label + "_half_spread_bps"], slippage_bps=PROTOCOL["slippage_bps_per_side"])
        comparisons[label]["execution"].update(entry=PROTOCOL["entry"], exit=PROTOCOL["exit"])
    statuses = dict(Counter(case["status"] for case in cases))
    return {"version": VERSION, "as_of": cutoff.isoformat(), "read_only": True, "protocol": dict(PROTOCOL),
            "status": "evaluated_proxy" if statuses.get("matured_matched_bar_proxy") else "no_matured_matched_outcomes",
            "coverage": {"supplied_records": len(cases), "eligible_entry_cases": len(opportunities),
                         "matured_matched_cases": statuses.get("matured_matched_bar_proxy", 0), "statuses": statuses},
            "comparisons": comparisons, "cases": cases,
            "limitations": [
                "Shared next-bar opens with assumed spreads/slippage are price proxies, not verified executable fills or live portfolio results.",
                "Bars received after their market time support reconstruction, not proof of contemporaneous bid/ask, liquidity or depth.",
                "Options, extended hours and event-specific/other holding horizons are excluded from these stock books.",
                "Original reference-to-horizon forecast accuracy differs from executable entry-to-exit net returns.",
                "Only complete matched horizon data enter books; missing/partial records remain coverage gaps and can bias the sample.",
                "Original horizon exits are modeled; intraday stops, targets, gaps, market impact, dividends and taxes are not replayed.",
                "Default reference drift/forecast guards, three positions and one entry attempt per source job apply equally; no rule is promoted.",
                "Missing session-close marks leave volatility/Sharpe unknown; sampled drawdown can miss intervening losses.",
                "Paired day-cluster intervals are descriptive; repeated stocks, shared market exposure and overlapping horizons remain dependent.",
            ]}
