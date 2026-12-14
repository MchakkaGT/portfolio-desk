"""Read official completed equity bars and detect unusual same-session moves."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite, sqrt
from statistics import mean
from time import monotonic

from .codex_mcp import CodexMcpError
from .market_sessions import EASTERN, market_window, regular_close
from .paper_discovery import _ticker


BAR_INTERVAL = timedelta(minutes=5)
EXTENDED_PROBE_INTERVAL = timedelta(minutes=10)
SIGNAL_BARS = 3
BASELINE_BARS = 6
EXTENDED_RAW_BARS = 12
HISTORY_BATCH = 10
MAX_SCAN_SYMBOLS = 150
MIN_MOVE_PCT = 0.8
MIN_RELATIVE_MOVE_PP = 0.45
MIN_RELATIVE_VOLUME = 1.75
MIN_VOLATILITY_MULTIPLE = 1.5
VOLATILITY_FLOOR_PCT = 0.15
SOURCE = "Robinhood regular-session completed split-adjusted 5-minute equity bars"
THRESHOLD_DEFAULTS = {
    "min_move_pct": MIN_MOVE_PCT,
    "min_relative_move_pp": MIN_RELATIVE_MOVE_PP,
    "min_relative_volume": MIN_RELATIVE_VOLUME,
    "min_volatility_multiple": MIN_VOLATILITY_MULTIPLE,
}


@dataclass(frozen=True)
class ObservationSession:
    name: str
    provider_session: str
    bounds: str
    trading_day: date
    start: datetime
    end: datetime


def _instant(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Intraday observations require a timezone.")
    return stamp.astimezone(timezone.utc)


def _symbols(values):
    return tuple(dict.fromkeys(symbol for value in values if (symbol := _ticker(value)) and symbol != "SPY"))


def observation_session(when, *, extended=False):
    """Map the trading window and feed label, separating the overnight ATS from early pre-market."""
    local = _instant(when).astimezone(EASTERN)
    day = local.date()
    if not extended:
        close = regular_close(day)
        if close is None or not time(9, 30) <= local.time() <= close:
            return None
        return ObservationSession("regular", "reg", "regular", day,
                                  _instant(datetime.combine(day, time(9, 30), EASTERN)),
                                  _instant(datetime.combine(day, close, EASTERN)))
    window = market_window(local)
    if window is None:
        return None
    start, end = _instant(window.start), _instant(window.end)
    provider = {"regular": "reg", "pre_market": "pre", "after_hours": "post",
                "overnight": "overnight"}[window.name]
    if window.name == "overnight":
        if time(4) <= local.time() < time(7):
            provider = "pre"
            start = max(start, _instant(datetime.combine(day, time(4), EASTERN)))
        else:
            boundary = datetime.combine(window.trading_day, time(4), EASTERN)
            end = min(end, _instant(boundary))
    return ObservationSession(window.name, provider, "regular" if provider == "reg" else "24_5",
                              window.trading_day, start, end)


def _completed(when, session):
    span = min(_instant(when), session.end) - session.start
    return session.start + span // BAR_INTERVAL * BAR_INTERVAL


def rotation_symbols(roster, slot, *, priority=(), cohort_size=90, priority_limit=30, extended=False):
    """Select one even cohort on the scheduled cadence and add priority names."""
    if (type(cohort_size) is not int or type(priority_limit) is not int or not 1 <= cohort_size <= 100
            or not 0 <= priority_limit <= MAX_SCAN_SYMBOLS - cohort_size):
        raise ValueError("Invalid intraday coverage limits.")
    members = () if getattr(roster, "expired", False) else tuple(sorted(_symbols(getattr(roster, "symbols", roster))))
    active = observation_session(slot, extended=extended)
    count = (len(members) + cohort_size - 1) // cohort_size
    index, cohort = None, ()
    if active and count:
        cadence = BAR_INTERVAL if active.name == "regular" else EXTENDED_PROBE_INTERVAL
        index = ((_completed(slot, active) - active.start) // cadence) % count
        each, extra = divmod(len(members), count)
        offset = index * each + min(index, extra)
        cohort = members[offset:offset + each + (index < extra)]
    priority_symbols = _symbols(priority)[:priority_limit] if active else ()
    return {"symbols": list(dict.fromkeys((*priority_symbols, *cohort))), "cohort": list(cohort),
            "priority": list(priority_symbols), "cohort_index": index, "cohort_count": count}


def _number(value):
    if isinstance(value, bool):
        raise ValueError("Boolean market data are invalid.")
    number = float(value)
    if not isfinite(number):
        raise ValueError("Market data must be finite.")
    return number


def _normalize(rows, stamps, provider_session):
    """Collect only unique observed bars with the expected feed tag and timestamps."""
    result, duplicates = {}, set()
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        try:
            stamp = _instant(row["begins_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if stamp not in stamps:
            continue
        if stamp in result:
            duplicates.add(stamp)
        result[stamp] = None
        interpolated = row.get("interpolated")
        if row.get("session") != provider_session or (interpolated is not None and interpolated is not False):
            continue
        try:
            open_, high, low, close, volume = (_number(row[field]) for field in (
                "open_price", "high_price", "low_price", "close_price", "volume",
            ))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if (1e-8 <= low <= min(open_, close) <= max(open_, close) <= high <= 10**9
                and 0 < volume <= 10**14 and volume.is_integer()):
            result[stamp] = {"open": open_, "high": high, "low": low, "close": close, "volume": volume}
    for stamp in duplicates:
        result[stamp] = None
    return result


def _window(now, extended):
    session = observation_session(now, extended=extended)
    if session is None:
        return session, (), "outside_supported_session" if extended else "outside_regular_session"
    end = _completed(now, session)
    backfill = SIGNAL_BARS + BASELINE_BARS if session.name == "regular" else EXTENDED_RAW_BARS
    count = min((end - session.start) // BAR_INTERVAL, backfill)
    if not count:
        reason = "no_completed_regular_bar" if session.name == "regular" else "no_completed_session_bar"
        return session, (), reason
    first = end - BAR_INTERVAL * count
    return session, tuple(first + BAR_INTERVAL * offset for offset in range(count)), None


def _thresholds(values):
    if values is None:
        return THRESHOLD_DEFAULTS
    if not isinstance(values, Mapping) or values.keys() - THRESHOLD_DEFAULTS.keys():
        raise ValueError("Unknown intraday detection thresholds.")
    try:
        merged = {**THRESHOLD_DEFAULTS, **{key: _number(value) for key, value in values.items()}}
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Intraday detection thresholds must be positive finite numbers.") from None
    if any(value <= 0 for value in merged.values()):
        raise ValueError("Intraday detection thresholds must be positive finite numbers.")
    return merged


def _record(symbol, status, reason, metrics=None):
    return {"symbol": symbol, "status": status, "reason": reason, "metrics": metrics or {}}


def _bar_gap(bars, stamps):
    if not bars:
        return "no_observed_bars"
    if not bars.get(stamps[-1]):
        return "latest_completed_bar_unavailable"
    if any(not bars.get(stamp) for stamp in stamps):
        return "missing_interpolated_or_invalid_bar"
    return None


def _move(start, finish):
    return 100 * (finish / start - 1)


def _detector(symbol, rows, benchmark, stamps, session, thresholds):
    stamps = stamps[-(SIGNAL_BARS + BASELINE_BARS):]
    if gap := _bar_gap(rows, stamps):
        return _record(symbol, "unavailable", gap), None
    if len(stamps) < SIGNAL_BARS + BASELINE_BARS:
        return _record(symbol, "unavailable", "too_early_for_matched_baseline"), None
    if gap := _bar_gap(benchmark, stamps):
        return _record(symbol, "unavailable", f"benchmark_{gap}"), None
    bars = [rows[stamp] for stamp in stamps]
    spy = [benchmark[stamp] for stamp in stamps]
    baseline, recent = bars[:-SIGNAL_BARS], bars[-SIGNAL_BARS:]
    spy_recent = spy[-SIGNAL_BARS:]
    move = _move(recent[0]["open"], recent[-1]["close"])
    benchmark_move = _move(spy_recent[0]["open"], spy_recent[-1]["close"])
    relative = move - benchmark_move
    relative_volume = mean(bar["volume"] for bar in recent) / mean(bar["volume"] for bar in baseline)
    returns = [_move(bar["open"], bar["close"]) for bar in baseline]
    realized = sqrt(SIGNAL_BARS * mean(value * value for value in returns))
    volatility_multiple = abs(move) / max(realized, VOLATILITY_FLOOR_PCT)
    up = move > 0
    new_extreme = (recent[-1]["close"] > max(bar["high"] for bar in baseline) if up else
                   recent[-1]["close"] < min(bar["low"] for bar in baseline))
    window_end = (stamps[-1] + BAR_INTERVAL).isoformat()
    source = SOURCE if session.name == "regular" else "Robinhood completed split-adjusted 5-minute equity bars"
    metrics = {"move_pct": move, "spy_move_pct": benchmark_move, "relative_move_pp": relative,
               "relative_volume": relative_volume, "recent_15m_realized_volatility_pct": realized,
               "volatility_multiple": volatility_multiple, "breaks_baseline_range": new_extreme,
               "volume_15m": sum(bar["volume"] for bar in recent),
               "estimated_dollar_volume_15m": sum(bar["close"] * bar["volume"] for bar in recent),
               "open": recent[0]["open"], "close": recent[-1]["close"],
               "window_start": stamps[-SIGNAL_BARS].isoformat(),
               "window_end": window_end, "latest_bar_completed_at": window_end, "source": source,
               "market_session": session.name, "provider_session": session.provider_session,
               "trading_day": session.trading_day.isoformat()}
    failures = []
    if abs(move) < thresholds["min_move_pct"]:
        failures.append("absolute_move_below_floor")
    if abs(relative) < thresholds["min_relative_move_pp"] or move * relative <= 0:
        failures.append("spy_relative_move_below_floor")
    if relative_volume < thresholds["min_relative_volume"]:
        failures.append("relative_volume_below_floor")
    if volatility_multiple < thresholds["min_volatility_multiple"]:
        failures.append("recent_volatility_multiple_below_floor")
    if failures:
        return {**_record(symbol, "clear", failures[0], metrics), "failed_criteria": failures}, None

    end = metrics["window_end"]
    evidence = {**metrics, "baseline_5m_bars": BASELINE_BARS, "signal_5m_bars": SIGNAL_BARS}
    tags = ["benchmark_relative_move", "volume_surge", "volatility_break"]
    if new_extreme:
        tags.append("breaks_baseline_high" if up else "breaks_baseline_low")
    event = {"key": f"intraday:{symbol}:{end}", "ticker": symbol, "symbol": symbol,
             "direction": "up" if up else "down", "score": round(abs(relative) * relative_volume, 6),
             "window_start": metrics["window_start"], "window_end": end, "source": "intraday_market_move",
             "market_session": session.name, "trading_day": session.trading_day.isoformat(),
             "research_only": session.name != "regular", "tags": tags, "evidence": evidence}
    return _record(symbol, "qualified", "unusual_intraday_move", metrics), event


def detect(symbol, bars, benchmark, *, now, extended=False, thresholds=None):
    """Evaluate one symbol from wire-format bars without I/O."""
    thresholds = _thresholds(thresholds)
    session, stamps, reason = _window(now, extended)
    if reason:
        return _record(symbol, "not_attempted", reason), None
    expected = frozenset(stamps)
    provider = session.provider_session
    return _detector(symbol, _normalize(bars, expected, provider), _normalize(benchmark, expected, provider),
                     stamps, session, thresholds)


def collect(client, symbols, *, now, deadline=None, extended=False, thresholds=None):
    """Collect and rank at most 150 names in official batches under a monotonic deadline."""
    now = _instant(now)
    names = _symbols(symbols)
    if len(names) > MAX_SCAN_SYMBOLS:
        raise ValueError("The intraday universe exceeds the request ceiling.")
    thresholds = _thresholds(thresholds)
    session, stamps, inactive = _window(now, extended)
    expected = frozenset(stamps)
    end = stamps[-1] + BAR_INTERVAL if stamps else None
    records, events, errors, bars = [], [], [], []
    calls = 0

    def read(batch):
        nonlocal calls
        if deadline is not None and monotonic() + getattr(client, "timeout", 20) >= deadline:
            return None
        calls += 1
        try:
            response = client.call("get_equity_historicals", {
                "symbols": list(batch), "bounds": session.bounds, "interval": "5minute", "adjustment_type": "split",
                "start_time": stamps[0].isoformat(), "end_time": end.isoformat(),
            })
        except (CodexMcpError, OSError):
            errors.append({"reason": "official_history_request_failed", "symbols": len(batch)})
            return {}
        normalized = {}
        for series in response.get("results", []) or []:
            if (not isinstance(series, dict) or series.get("symbol") not in batch
                    or series.get("interval") != "5minute" or series.get("bounds") != session.bounds):
                continue
            symbol = series["symbol"]
            normalized[symbol] = ({} if symbol in normalized else
                                  _normalize(series.get("bars"), expected, session.provider_session))
        for symbol, observations in normalized.items():
            bars.extend({"ticker": symbol, "start_at": stamp.isoformat(),
                         "completed_at": (stamp + BAR_INTERVAL).isoformat(),
                         "session": session.provider_session, "market_session": session.name,
                         "trading_day": session.trading_day.isoformat(), **bar}
                        for stamp, bar in sorted(observations.items()) if bar is not None)
        return normalized

    stop, benchmark = inactive, {}
    if names and stop is None:
        payload = read(("SPY",))
        if payload is None:
            stop = "discovery_deadline"
        else:
            benchmark = payload.get("SPY", {})
    if names and stop is None:
        consecutive_failures = 0
        for offset in range(0, len(names), HISTORY_BATCH):
            batch = names[offset:offset + HISTORY_BATCH]
            error_count = len(errors)
            payload = read(batch)
            if payload is None:
                stop = "discovery_deadline"
                break
            consecutive_failures = consecutive_failures + 1 if len(errors) > error_count else 0
            for symbol in batch:
                if len(errors) > error_count:
                    records.append(_record(symbol, "unavailable", "official_history_request_failed"))
                    continue
                row, event = _detector(symbol, payload.get(symbol, {}), benchmark, stamps, session, thresholds)
                records.append(row)
                if event:
                    events.append(event)
            if consecutive_failures == 2:
                stop = "official_broker_backpressure"
                break
    if stop is not None:
        records.extend(_record(symbol, "not_attempted", stop) for symbol in names[len(records):])
    counts = {key: sum(row["status"] == key for row in records)
              for key in ("qualified", "clear", "unavailable", "not_attempted")}
    events.sort(key=lambda event: (-event["score"], event["symbol"]))
    return {"as_of": now.isoformat(), "window_start": stamps[0].isoformat() if stamps else None,
            "window_end": end.isoformat() if end else None,
            "market_session": session.name if session else None,
            "provider_session": session.provider_session if session else None,
            "trading_day": session.trading_day.isoformat() if session else None,
            "bounds": session.bounds if session else None,
            "criteria": {"completed_bar_minutes": 5, "signal_bars": SIGNAL_BARS, "baseline_bars": BASELINE_BARS,
                         "minimum_absolute_move_pct": thresholds["min_move_pct"],
                         "minimum_absolute_relative_move_pp": thresholds["min_relative_move_pp"],
                         "requires_relative_move_same_direction": True,
                         "minimum_relative_volume": thresholds["min_relative_volume"],
                         "minimum_volatility_multiple": thresholds["min_volatility_multiple"],
                         "volatility_floor_pct": VOLATILITY_FLOOR_PCT},
            "coverage": {"requested": len(names), "broker_calls": calls, **counts},
            "records": records, "events": events, "errors": errors, "bars": bars}
