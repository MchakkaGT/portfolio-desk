"""Discover Paper Lab candidates using a rotating universe and official market reads."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from io import StringIO
from itertools import takewhile
from math import isfinite
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .codex_mcp import CodexMcpError
from .data_paths import PRIVATE_DIR
from .market import EASTERN
from .quant import normalize_daily_bars, technical_analysis


SOURCE = "https://github.com/datasets/s-and-p-500-companies"
LICENSE = "https://opendatacommons.org/licenses/pddl/1-0/"
REVISION_URL = "https://api.github.com/repos/datasets/s-and-p-500-companies/commits?path=data/constituents.csv&per_page=1"
RAW_PREFIX = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/"
SEED_REVISION = "05c998c3e714b8dc9b621239bbdef92bccefc376"
SEED_PUBLISHED_AT = "2026-11-05T03:55:16+00:00"
SEED_FILE = Path(__file__).with_name("sp500_seed.txt")
DEFAULT_CACHE = PRIVATE_DIR / "sp500_roster.json"
REFRESH_INTERVAL = timedelta(days=7)
MAX_REFRESH_AGE = timedelta(days=35)
MAX_BYTES = 256_000
HISTORY_BATCH = 10
QUOTE_BATCH = 20
HISTORY_CALENDAR_DAYS = 120
MIN_CALL_INTERVAL = .25
MIN_SESSIONS = 51
MIN_CLOSE = 5
MIN_DAILY_DOLLAR_VOLUME = 5_000_000
MIN_MOVE_PCT = 3.0
MIN_MOVE_RELATIVE_TO_SPY_PP = 2.0
MIN_MOVE_RELATIVE_VOLUME = 1.75
EVENT_SOURCES = ("deferred_signal", "earnings", "material_news", "holding", "watchlist")
SHORTLIST_SOURCES = ("earnings", "material_news", "market_move", "holding", "watchlist")
EVENT_SCAN_LIMIT = 8
SYMBOL_PATTERN = r"[A-Z][A-Z0-9]{0,6}(?:[.\-][A-Z0-9]{1,4})?"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _download(url):
    if url != REVISION_URL and not re.fullmatch(re.escape(RAW_PREFIX) + r"[0-9a-f]{40}/data/constituents\.csv", url):
        raise ValueError("Unexpected public roster source.")
    request = Request(url, headers={"User-Agent": "Portfolio-Desk/1.0"})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("The public roster response was too large.")
    return data.decode("utf-8-sig")


def _time(value):
    when = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if when.utcoffset() is None:
        raise ValueError("A time zone is required.")
    return when.astimezone(timezone.utc)


def _ticker(value):
    value = value.strip().upper() if isinstance(value, str) else ""
    return value if re.fullmatch(SYMBOL_PATTERN, value) else None


def _validate_symbols(values):
    symbols = [_ticker(value) for value in values]
    if None in symbols or not 490 <= len(symbols) <= 520 or len(set(symbols)) != len(symbols):
        raise ValueError("The public S&P 500 roster failed its symbol checks.")
    return tuple(sorted(symbols))


def _refresh_roster(fetch, now):
    record = json.loads(fetch(REVISION_URL))[0]
    revision = record["sha"]
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("The public roster revision is invalid.")
    published = _time(record["commit"]["committer"]["date"])
    if published > now or published < _time(SEED_PUBLISHED_AT):
        raise ValueError("The roster revision is outside the valid date range.")
    rows = csv.DictReader(StringIO(fetch(f"{RAW_PREFIX}{revision}/data/constituents.csv")))
    if rows.fieldnames is None or "Symbol" not in rows.fieldnames:
        raise ValueError("The public roster omits the Symbol field.")
    symbols = _validate_symbols(row["Symbol"] for row in rows)
    return symbols, revision, published, now


@dataclass(frozen=True)
class Roster:
    symbols: tuple[str, ...]
    source: dict
    stale: bool = False
    expired: bool = False


def load_roster(path=DEFAULT_CACHE, *, now=None, refresh=True, fetch=_download, check=None):
    """Load a validated weekly cache or the pinned public ticker-only seed."""
    now = _time(now or datetime.now(timezone.utc))
    path = Path(path)
    cache_error = None
    published = _time(SEED_PUBLISHED_AT)
    seed = SEED_FILE.read_text(encoding="utf-8").splitlines()
    symbols = _validate_symbols(word for line in seed if not line.startswith("#") for word in line.split())
    revision, checked, origin = SEED_REVISION, None, "bundled_seed"
    try:
        with path.open("rb") as cache:
            raw = cache.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("The local roster cache was too large.")
        data = json.loads(raw)
        cached_symbols = _validate_symbols(data["symbols"])
        cached_revision = data["revision"]
        cached_published, cached_checked = _time(data["published_at"]), _time(data["checked_at"])
        if (not isinstance(cached_revision, str) or not re.fullmatch(r"[0-9a-f]{40}", cached_revision)
                or not published <= cached_published <= cached_checked <= now):
            raise ValueError("The local roster cache has invalid provenance.")
        symbols, revision, published, checked, origin = cached_symbols, cached_revision, cached_published, cached_checked, "cache"
    except FileNotFoundError:
        pass
    except (OSError, TypeError, ValueError, KeyError, OverflowError):
        cache_error = "The local S&P 500 roster cache could not be used."

    if refresh and (checked is None or now - checked >= REFRESH_INTERVAL):
        try:
            symbols, revision, published, checked = _refresh_roster(fetch, now)
        except (HTTPError, URLError, OSError, TypeError, ValueError, KeyError, IndexError, OverflowError, csv.Error):
            cache_error = "The public roster refresh failed; using the last verified snapshot."
        else:
            origin = "refreshed"
            data = {"symbols": symbols, "revision": revision, "published_at": published.isoformat(), "checked_at": checked.isoformat()}
            if check is not None:
                check()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as pending:
                    name = Path(pending.name)
                    try:
                        json.dump(data, pending)
                        pending.close()
                        if check is not None:
                            check()
                        name.replace(path)
                    finally:
                        name.unlink(missing_ok=True)
            except OSError:
                cache_error = "The verified public roster was used but could not be cached."

    verified_at = checked or published
    stale = now - verified_at >= REFRESH_INTERVAL
    expired = now - verified_at >= MAX_REFRESH_AGE or verified_at > now
    return Roster(symbols, {
        "source_url": f"{SOURCE}/blob/{revision}/data/constituents.csv", "license_url": LICENSE,
        "revision": revision, "published_at": published.isoformat(), "checked_at": checked.isoformat() if checked else None,
        "origin": origin, "stale": stale, "expired": expired, "symbols": len(symbols), "warning": cache_error,
    }, stale=stale, expired=expired)


def _rotation(symbols, now, scan_limit):
    if not symbols:
        return (), None, 0
    # The weekday ordinal keeps the three Eastern slots continuous across weekends.
    local = now.astimezone(EASTERN)
    weeks, weekday = divmod(local.date().toordinal() - 1, 7)
    slot = sum(local.time() >= boundary for boundary in (time(13, 30), time(15, 30)))
    count = (len(symbols) + scan_limit - 1) // scan_limit
    index = (3 * (5 * weeks + min(weekday, 4)) + slot) % count
    start = index * scan_limit
    return symbols[start:start + scan_limit], index, count


def _source_symbols(holdings, watchlist, news, earnings, today):
    for source, symbols in (("holding", holdings), ("watchlist", watchlist)):
        for item in symbols:
            if symbol := _ticker(item):
                yield symbol, source, None
    for row in news:
        if isinstance(row, dict) and (symbol := _ticker(row.get("symbol") or row.get("ticker"))):
            yield symbol, "material_news", {key: row[key] for key in ("key", "date", "title") if isinstance(row.get(key), str)}
    for row in earnings:
        if not isinstance(row, dict) or not (symbol := _ticker(row.get("symbol"))):
            continue
        report = row.get("report") or {}
        eps = row.get("eps") or {}
        try:
            report_date = date.fromisoformat(report.get("date"))
        except (TypeError, ValueError):
            continue
        if not report.get("verified") or eps.get("actual") is not None or report_date < today:
            continue
        yield symbol, "earnings", {"date": report_date.isoformat(), "timing": report.get("timing"), "eps_estimate": eps.get("estimate")}


def _number(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def _history(row, now):
    bars = list(normalize_daily_bars(row.get("bars") or []))
    return sorted((bar for bar in bars if not bar["interpolated"] and _time(bar["timestamp"]) <= now),
                  key=lambda bar: bar["timestamp"])


def _evaluate(symbol, bars, benchmark, now):
    analysis = technical_analysis(bars, as_of=now)
    by_day = {bar["timestamp"][:10]: bar for bar in bars}
    reference_days = list(benchmark)
    if len(reference_days) < MIN_SESSIONS or any(day not in by_day for day in reference_days[-MIN_SESSIONS:]):
        return {}, None, None, None, None, "incomplete_matched_history"
    if analysis["last_bar_at"][:10] != reference_days[-1]:
        return {}, None, None, None, None, "latest_session_mismatch"
    prices = [float(by_day[day]["close"]) for day in reference_days[-MIN_SESSIONS:]]
    volume = mean(float(by_day[day]["volume"]) * float(by_day[day]["close"]) for day in reference_days[-20:])
    close = prices[-1]
    momentum = 100 * (close / prices[-21] - 1)
    spy_momentum = 100 * (benchmark[reference_days[-1]] / benchmark[reference_days[-21]] - 1)
    relative = momentum - spy_momentum
    short_trend = 100 * (close / analysis["sma"]["20"] - 1)
    long_trend = 100 * (close / analysis["sma"]["50"] - 1)
    volatility = analysis["historical_volatility_20_annual_pct"]
    prior_volume = mean(float(by_day[day]["volume"]) for day in reference_days[-21:-1])
    relative_volume = float(by_day[reference_days[-1]]["volume"]) / prior_volume if prior_volume else None
    daily_move = 100 * (close / prices[-2] - 1)
    daily_spy_move = 100 * (benchmark[reference_days[-1]] / benchmark[reference_days[-2]] - 1)
    metrics = {
        "last_completed_bar_date": reference_days[-1], "last_daily_bar_close": close,
        "sma20_distance_pct": round(short_trend, 4), "sma50_distance_pct": round(long_trend, 4),
        "momentum_20_pct": round(momentum, 4), "spy_momentum_20_pct": round(spy_momentum, 4),
        "relative_strength_to_spy_20_pp": round(relative, 4), "annualized_volatility_20_pct": volatility,
        "relative_volume_20": relative_volume, "mean_daily_dollar_volume_20": round(volume),
        "daily_move_pct": daily_move, "daily_spy_move_pct": daily_spy_move,
        "daily_move_relative_to_spy_pp": daily_move - daily_spy_move,
    }
    if close < MIN_CLOSE or volume < MIN_DAILY_DOLLAR_VOLUME:
        return metrics, None, None, None, None, "below_price_or_liquidity_floor"
    horizon_risk = max(volatility * (20 / 252) ** .5, 1.0)
    trend = (0.25 * short_trend + 0.20 * long_trend + 0.25 * momentum + 0.30 * relative) / horizon_risk
    volume_weight = min(max(relative_volume or 1.0, 0.5), 2.0) ** .25
    score = round(abs(trend) * volume_weight, 6)
    contiguous_days = list(takewhile(by_day.__contains__, reversed(reference_days)))
    history = [{"date": day, "close": float(by_day[day]["close"]), "benchmark_close": benchmark[day]}
               for day in reversed(contiguous_days)]
    direction = "up" if trend > .15 else "down" if trend < -.15 else "mixed"
    return metrics, score, direction, history, analysis, None


def _market_move(metrics):
    move = metrics["daily_move_pct"]
    relative_move = metrics["daily_move_relative_to_spy_pp"]
    volume = metrics["relative_volume_20"]
    if (abs(move) < MIN_MOVE_PCT or abs(relative_move) < MIN_MOVE_RELATIVE_TO_SPY_PP
            or move * relative_move <= 0 or volume is None or volume < MIN_MOVE_RELATIVE_VOLUME):
        return None
    return {"date": metrics["last_completed_bar_date"], "daily_move_pct": move,
            "relative_move_to_spy_pp": relative_move, "relative_volume_20": volume,
            "unusual_move_score": round(abs(relative_move) * volume, 6)}


def _reference(row, now, latest_day):
    close = row.get("close") or {}
    if close.get("interpolated") is not False:
        return None
    try:
        close_day = date.fromisoformat(close.get("date"))
    except (TypeError, ValueError):
        return None
    price = _number(close.get("price"))
    if price is None or price <= 0 or close_day < date.fromisoformat(latest_day):
        return None
    stamp = datetime.combine(close_day, time(16), EASTERN)
    if stamp > now:
        return None
    return {"price": price, "as_of": stamp.isoformat(), "source": "Robinhood official settled close",
            "provider_source": close.get("source"), "matches_latest_history_bar": close.get("date") == latest_day}


def _fundamentals(row, today):
    try:
        as_of = date.fromisoformat(row.get("market_date"))
    except (TypeError, ValueError):
        return None
    if not today - timedelta(days=4) <= as_of <= today:
        return None
    return {"as_of": as_of.isoformat(), "source": "Robinhood equity fundamentals",
            "pe_ttm": _number(row.get("pe_ratio")), "price_to_book": _number(row.get("pb_ratio")),
            "market_cap_usd": _number(row.get("market_cap")), "average_volume_30": _number(row.get("average_volume_30_days")),
            "sector": row.get("sector"), "industry": row.get("industry")}


def _apply_fundamental_scores(rows):
    peers = defaultdict(list)
    for row in rows:
        data = row["fundamentals"] or {}
        sector = data.get("sector")
        if not sector:
            continue
        for field in ("pe_ttm", "price_to_book"):
            ratio = data.get(field)
            if ratio is not None and ratio > 0:
                peers[sector, field].append(ratio)
    for row in rows:
        data = row["fundamentals"] or {}
        sector = data.get("sector")
        preferences = []
        for field in ("pe_ttm", "price_to_book"):
            ratio = data.get(field)
            population = peers.get((sector, field), ())
            if ratio is not None and ratio > 0 and len(population) >= 3:
                preferences.append(mean((peer > ratio) - (peer < ratio) for peer in population))
        direction = {"up": 1, "down": -1, "mixed": 0}[row["direction"]]
        modifier = 0.10 * direction * mean(preferences) if preferences else 0
        row["metrics"].update(technical_score=row["score"], valuation_score_modifier=round(modifier, 6),
                              valuation_comparisons=len(preferences))
        row["score"] = round(row["score"] * (1 + modifier), 6)


def _deferred_event(item):
    """Carry the original signal into research with its observation time."""
    event = {"observed_at": item["observed_at"], "reason": item["reason"]}
    evidence = item.get("evidence") or {}
    metrics = evidence.get("metrics") or {}
    original = {}
    for key in ("move_pct", "spy_move_pct", "relative_move_pp", "relative_volume", "volatility_multiple"):
        value = _number(metrics.get(key))
        if value is not None:
            original[key] = value
    if evidence.get("direction") in ("up", "down"):
        original["direction"] = evidence["direction"]
    for key in ("window_start", "window_end"):
        if isinstance(evidence.get(key), str):
            original[key] = evidence[key][:64]
    if original:
        event["original_signal"] = original
    return event


def discover(client, roster, *, now=None, deadline=None, holdings=(), watchlist=(), news=(), earnings=(),
             scan_limit=60, candidate_limit=8, trigger=None, deferred=()):
    """Rank one roster chunk plus attributable event candidates within a monotonic deadline.

    The caller verifies material news and passes official earnings rows. This
    screen prioritizes research. It never provides a simulated execution quote.
    """
    now = _time(now or datetime.now(timezone.utc))
    if not 1 <= scan_limit <= 100 or not 1 <= candidate_limit <= QUOTE_BATCH:
        raise ValueError("Invalid Paper Lab discovery limits.")
    today = now.astimezone(EASTERN).date()
    cohort, chunk, chunks = _rotation(() if roster.expired or trigger else roster.symbols, now, scan_limit)
    records = {}

    def add_symbol(symbol, source, event=None):
        row = records.setdefault(symbol, {"symbol": symbol, "sources": [], "events": [], "status": "not_attempted",
                                         "reason": "awaiting_history", "rank": None, "score": None,
                                         "direction": None, "metrics": {}, "fundamentals": None})
        if source not in row["sources"]:
            row["sources"].append(source)
        if event is not None:
            data = {"source": source, **event}
            if data not in row["events"]:
                row["events"].append(data)

    for symbol, source, event in _source_symbols(holdings, watchlist, news, earnings, today):
        if trigger is None or symbol == trigger["ticker"]:
            add_symbol(symbol, source, event)
    for item in deferred[:2]:
        if trigger is None or item["ticker"] == trigger["ticker"]:
            add_symbol(item["ticker"], "deferred_signal", _deferred_event(item))
    selected = set(cohort)
    event_symbols = []
    if trigger is not None:
        ticker = trigger["ticker"]
        add_symbol(ticker, "intraday_trigger")
        selected.add(ticker)
        event_symbols.append(ticker)
    for source in EVENT_SOURCES:
        symbols = [row["symbol"] for row in records.values() if source in row["sources"]]
        available = max(0, EVENT_SCAN_LIMIT - sum(symbol in selected for symbol in symbols))
        additions = [symbol for symbol in symbols if symbol not in selected][:available]
        event_symbols.extend(additions)
        selected.update(additions)
    for symbol in cohort:
        add_symbol(symbol, "sp500_rotation")
    for row in records.values():
        if row["symbol"] not in selected:
            row["reason"] = "event_source_batch_limit"

    errors, calls, last_request = [], 0, None

    def request(tool, symbols, *, reserve=0):
        nonlocal calls, last_request
        timeout = _number(getattr(client, "timeout", 12)) or 12
        now_monotonic = monotonic()
        wait = 0 if last_request is None else max(0, last_request + MIN_CALL_INTERVAL - now_monotonic)
        if deadline is not None and now_monotonic + wait + timeout + reserve >= deadline:
            return None
        if wait:
            sleep(wait)
        payload = {"symbols": symbols}
        if tool == "get_equity_historicals":
            payload.update(interval="day", bounds="regular", adjustment_type="split",
                           start_time=(today - timedelta(days=HISTORY_CALENDAR_DAYS)).isoformat(), end_time=now.isoformat())
        calls += 1
        last_request = monotonic()
        try:
            return client.call(tool, payload)
        except (CodexMcpError, OSError):
            errors.append({"tool": tool, "symbols": len(symbols), "reason": "official_request_unavailable"})
            return {}

    benchmark, histories, technicals, data, market_technical = {}, {}, {}, None, None
    if selected:
        data = request("get_equity_historicals", ["SPY"])
        if data:
            result = next((row for row in data.get("results") or [] if row and row.get("symbol") == "SPY"), {})
            try:
                bars = _history(result, now)
                market_technical = technical_analysis(bars, as_of=now)
                benchmark = {bar["timestamp"][:10]: float(bar["close"]) for bar in bars}
            except (KeyError, ArithmeticError, TypeError, ValueError):
                errors.append({"tool": "get_equity_historicals", "symbols": 1, "reason": "invalid_benchmark_history"})
    benchmark_ready = (len(benchmark) >= MIN_SESSIONS and
                       today - date.fromisoformat(next(reversed(benchmark))) <= timedelta(days=4))
    stop_reason = "discovery_deadline" if selected and data is None else "benchmark_history_unavailable"
    market_moves = {}
    if benchmark_ready:
        orderly = [*event_symbols, *cohort]
        failures = 0
        stop_reason = "discovery_deadline"
        for start in range(0, len(orderly), HISTORY_BATCH):
            batch = orderly[start:start + HISTORY_BATCH]
            data = request("get_equity_historicals", batch, reserve=15)
            if data is None:
                break
            by_symbol = {_ticker(row.get("symbol")): row for row in data.get("results") or [] if isinstance(row, dict)}
            for symbol in batch:
                row = records[symbol]
                result = by_symbol.get(symbol)
                if not result:
                    row.update(status="unavailable", reason="official_history_unavailable")
                    continue
                try:
                    metrics, score, direction, history, technical, reason = _evaluate(symbol, _history(result, now), benchmark, now)
                except (KeyError, ArithmeticError, TypeError, ValueError):
                    row.update(status="unavailable", reason="invalid_official_history")
                    continue
                row.update(metrics=metrics, score=score, direction=direction, reason=reason,
                           status="filtered" if reason else "ranked")
                if history is not None:
                    histories[symbol] = history
                    technicals[symbol] = technical
                    if move := _market_move(metrics):
                        market_moves[symbol] = move["unusual_move_score"]
                        add_symbol(symbol, "market_move", move)
            failures = failures + 1 if not data else 0
            if failures == 2:
                stop_reason = "official_broker_backpressure"
                break
    for row in records.values():
        if row["reason"] == "awaiting_history":
            row["reason"] = stop_reason

    ranked = sorted((row for row in records.values() if row["status"] == "ranked"),
                    key=lambda row: (-row["score"], row["symbol"]))
    ranked_symbols = [row["symbol"] for row in ranked]
    for start in range(0, len(ranked_symbols), QUOTE_BATCH):
        batch = ranked_symbols[start:start + QUOTE_BATCH]
        data = request("get_equity_fundamentals", batch, reserve=15)
        if data is None:
            errors.append({"tool": "get_equity_fundamentals", "symbols": len(ranked_symbols) - start,
                           "reason": "discovery_deadline"})
            break
        for row in data.get("results") or []:
            if isinstance(row, dict) and row.get("symbol") in batch:
                records[row["symbol"]]["fundamentals"] = _fundamentals(row, today)
        if not data:
            break
    _apply_fundamental_scores(ranked)
    ranked.sort(key=lambda row: (-row["score"], row["symbol"]))
    for number, row in enumerate(ranked, 1):
        row["rank"] = number
    chosen = {}
    for source in SHORTLIST_SOURCES:
        if len(chosen) >= candidate_limit:
            break
        eligible = [row for row in ranked if source in row["sources"] and row["symbol"] not in chosen]
        if source == "market_move":
            eligible.sort(key=lambda row: (-market_moves[row["symbol"]], row["symbol"]))
        row = next(iter(eligible), None)
        if row is not None:
            chosen[row["symbol"]] = row
    for row in ranked:
        if len(chosen) >= candidate_limit:
            break
        if row["direction"] != "mixed" or row["sources"] != ["sp500_rotation"]:
            chosen.setdefault(row["symbol"], row)

    # A finalist selected on other grounds may also have an outstanding
    # signal. Attach its dated evidence after ranking so selection is unchanged.
    for item in deferred[2:]:
        if item["ticker"] in chosen:
            add_symbol(item["ticker"], "deferred_signal", _deferred_event(item))

    reference_rows = {}
    if chosen:
        batch = list(chosen)
        payload = request("get_equity_quotes", batch)
        if payload is None:
            errors.append({"tool": "get_equity_quotes", "symbols": len(batch), "reason": "discovery_deadline"})
        else:
            for row in payload.get("results") or []:
                if isinstance(row, dict):
                    symbol = _ticker(row.get("symbol") or (row.get("close") or {}).get("symbol") or
                                     (row.get("quote") or {}).get("symbol"))
                    if symbol in chosen:
                        reference_rows[symbol] = row
    shortlist = []
    for symbol, row in chosen.items():
        reference = _reference(reference_rows.get(symbol, {}), now, row["metrics"]["last_completed_bar_date"])
        shortlist.append({**row, "history": histories[symbol], "technical": technicals[symbol], "reference": reference})
    return {
        "as_of": now.isoformat(), "roster": roster.source,
        "criteria": {"min_close_usd": MIN_CLOSE, "min_mean_daily_dollar_volume_20": MIN_DAILY_DOLLAR_VOLUME,
                     "min_matched_sessions": MIN_SESSIONS, "max_benchmark_age_days": 4,
                     "history_calendar_days": HISTORY_CALENDAR_DAYS, "max_per_event_source": EVENT_SCAN_LIMIT,
                     "maximum_valuation_score_adjustment_pct": 10, "minimum_sector_ratio_comparables": 3,
                     "market_move": {"minimum_absolute_move_pct": MIN_MOVE_PCT,
                                     "minimum_absolute_relative_to_spy_pp": MIN_MOVE_RELATIVE_TO_SPY_PP,
                                     "requires_relative_move_same_direction": True,
                                     "minimum_volume_multiple_of_prior_20": MIN_MOVE_RELATIVE_VOLUME,
                                     "includes_only_completed_non_interpolated_daily_bars": True}},
        "coverage": {"roster_symbols": len(roster.symbols), "rotation_chunk": chunk, "rotation_chunks": chunks,
                     "rotation_symbols": len(cohort), "selected_symbols": len(selected), "broker_calls": calls,
                     "unusual_market_moves": len(market_moves),
                     "fundamentals_available": sum(row["fundamentals"] is not None for row in ranked),
                     **{status: sum(row["status"] == status for row in records.values())
                        for status in ("ranked", "filtered", "unavailable", "not_attempted")}},
        "records": list(records.values()), "shortlist": shortlist, "market_technical": market_technical, "errors": errors,
    }
