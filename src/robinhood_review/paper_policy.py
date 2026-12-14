"""Deterministic bounds and execution parameters for the scheduled experiment."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median
from urllib.parse import urlsplit
from uuid import UUID

from .market import EASTERN, option_contract
from .market_sessions import in_regular_session, market_window, regular_close
from .schedule import _expected, definitions


POLICY = "earnings-regular-v2"
BROAD_POLICY = "market-and-earnings-v3"
INTRADAY_POLICY = "market-and-earnings-intraday-v1"
EXTENDED_POLICY = "extended-equities-v1"
MODEL = "gpt-6.1-sol"
ANALYSIS_VERSION = "quant-evidence-v1"
SLIPPAGE_BPS = Decimal("5")
OPTION_FEE = Decimal("0.65")
SWING_SESSIONS = 3
MIN_SWING_SAMPLES = 20
MAX_FORECAST_PRICE_DRIFT_PCT = Decimal("1")


def forecast_entry_guard(choice):
    if not choice.get("reference_price"):
        return None
    return {"reference": choice["reference_price"], "direction": choice["direction"],
            "expected_move_pct": choice["expected_underlying_pct"], "maximum_drift_pct": str(MAX_FORECAST_PRICE_DRIFT_PCT)}


def swing_window(now, *, extended=False):
    """Use the first existing monitor slot on the third later trading session."""
    window = market_window(now)
    if window is None or (not extended and window.name != "regular"):
        raise ValueError("Market entries require a regular session.")
    day, entry_end = window.trading_day, window.end
    sessions = 0
    while sessions < SWING_SESSIONS:
        day += timedelta(days=1)
        if regular_close(day) is not None:
            sessions += 1
        if day > now.astimezone(EASTERN).date() + timedelta(days=14):
            raise ValueError("The supported trading calendar does not cover this exit.")
    start = datetime.combine(day, time(0), EASTERN)
    slots = _expected(definitions()["paper"], start, start + timedelta(days=1))
    exit_at = next((slot for slot in slots if in_regular_session(slot)), None)
    if exit_at is None:
        raise ValueError("No scheduled monitor covers the planned exit.")
    return {"entry_deadline": entry_end.isoformat(), "exit_after": exit_at.isoformat()}


def swing_scenarios(history):
    """Use nonoverlapping completed close-to-close returns at the strategy horizon."""
    prices = [Decimal(str(row["close"])) for row in history]
    if any(not price.is_finite() or price <= 0 for price in prices):
        raise ValueError("Scenario prices must be finite positive completed closes.")
    endpoints = list(reversed(prices[::-SWING_SESSIONS]))
    moves = [(right / left - 1) * 100 for left, right in zip(endpoints, endpoints[1:])]
    negative = [move for move in moves if move < 0]
    nonnegative = [move for move in moves if move >= 0]
    if len(moves) < MIN_SWING_SAMPLES or not negative or not any(move > 0 for move in nonnegative):
        raise ValueError("Swing scenarios need 20 nonoverlapping three-session returns with gains and losses.")
    return [{"move_pct": str(sum(group) / len(group)), "weight": str(Decimal(len(group)) / len(moves))}
            for group in (negative, nonnegative)], len(moves)


def event_window(report, now):
    """Return a conservative release bound and the first scheduled post-event exit."""
    if report.get("verified") is not True or report.get("timing") not in {"am", "pm"}:
        raise ValueError("The issuer-confirmed report needs a known AM or PM session.")
    day = date.fromisoformat(report["date"])
    close = regular_close(day)
    if close is None:
        raise ValueError("The report date is outside the supported regular-session calendar.")
    if report["timing"] == "am":
        earliest = datetime.combine(day, time(0), EASTERN)
        latest = datetime.combine(day, time(9, 30), EASTERN)
    else:
        earliest = datetime.combine(day, close, EASTERN)
        latest = datetime.combine(day + timedelta(days=1), time(0), EASTERN)
    if now >= earliest:
        raise ValueError("The report may already have been released.")
    slots = _expected(definitions()["paper"], latest, now + timedelta(days=7))
    exit_at = next((slot for slot in slots if in_regular_session(slot)), None)
    if exit_at is None:
        raise ValueError("No regular monitoring slot is available after the report.")
    return {"entry_deadline": earliest.isoformat(), "release_bound": latest.isoformat(),
            "exit_after": exit_at.isoformat()}


def historical_scenarios(history, *, options=False):
    """Group observed price reactions. These are empirical stress inputs, not trained probabilities."""
    samples = [row for row in history.get("events", []) if row.get("reaction_pct") is not None][-8:]
    groups = {"down": [], "flat": [], "up": []}
    for row in samples:
        move = Decimal(str(row["reaction_pct"]))
        groups["down" if move < Decimal("-.25") else "up" if move > Decimal(".25") else "flat"].append(move)
    if len(samples) < 4 or not groups["down"] or not groups["up"]:
        raise ValueError("Fewer than four usable historical reactions or missing both sides of the move distribution.")
    scenarios = [{"move_pct": str(median(values)), "weight": str(Decimal(len(values)) / len(samples))}
                 for values in groups.values() if values]
    if options:
        for scenario in scenarios:
            scenario["iv_multiplier"] = "0.65"
    return samples, scenarios


def _standard_multiplier(value):
    try:
        return Decimal(str(value)) == 100
    except (InvalidOperation, ValueError):
        return False


def _single_equity_underlying(client, chain, symbol):
    underlyings = chain.get("underlying_instruments") or []
    if len(underlyings) != 1 or not isinstance(underlyings[0], dict):
        return False
    underlying = underlyings[0]
    if underlying.get("symbol") == symbol:
        return True
    if underlying.get("symbol") not in {None, ""} or not underlying.get("instrument"):
        return False
    # Compare identifiers returned by two read-only tools. Do not follow the
    # URL in the chain response, which can point to a broker-internal host.
    try:
        chain_id = UUID(urlsplit(underlying["instrument"]).path.rstrip("/").rsplit("/", 1)[-1])
    except (TypeError, ValueError):
        return False
    found = client.call("search", {"query": symbol, "asset_type": "instrument", "limit": 5}).get("results") or []
    ids = {row["instrument_id"].lower() for row in found if row.get("symbol") == symbol and row.get("instrument_id")}
    return ids == {str(chain_id)}


def choose_option(client, symbol, side, spot, exit_at):
    """Choose the nearest-to-spot standard contract with time after the scheduled exit."""
    if side not in {"call", "put"}:
        raise ValueError("Only single long equity calls or puts are supported.")
    chains = client.call("get_option_chains", {"underlying_symbol": symbol}).get("chains") or []
    eligible = []
    for chain in chains:
        if (not chain or chain.get("symbol") != symbol or chain.get("can_open_position") is not True
                or chain.get("settle_on_open") is not False or not _standard_multiplier(chain.get("trade_value_multiplier"))
                or chain.get("cash_component") is not None
                or not _single_equity_underlying(client, chain, symbol)):
            continue
        exit_day = exit_at.astimezone(EASTERN).date()
        for raw in chain.get("expiration_dates") or []:
            expiration = date.fromisoformat(raw)
            if 2 <= (expiration - exit_day).days <= 35 and regular_close(expiration):
                eligible.append((expiration, chain["id"]))
    if not eligible:
        raise ValueError("No standard equity expiration safely after the expiry-risk cutoff.")
    expiration, chain_id = min(eligible)
    params = {"chain_id": chain_id, "expiration_dates": expiration.isoformat(), "type": side, "tradability": "tradable"}
    candidates, seen = [], set()
    for _ in range(10):
        page = client.call("get_option_instruments", params)
        for row in page.get("instruments") or []:
            if (not row or row.get("chain_id") != chain_id or row.get("chain_symbol") != symbol
                    or row.get("type") != side or row.get("expiration_date") != expiration.isoformat()
                    or row.get("underlying_type") != "equity" or row.get("state") != "active"
                    or row.get("tradability") != "tradable" or not _standard_multiplier(row.get("trade_value_multiplier"))
                    or not row.get("sellout_datetime")):
                continue
            cutoff = datetime.fromisoformat(row["sellout_datetime"])
            strike = Decimal(row["strike_price"])
            if cutoff.utcoffset() is not None and cutoff > exit_at and strike > 0:
                candidates.append((abs(strike - spot), strike, row["id"]))
        cursor = page.get("next")
        if not cursor:
            break
        if cursor in seen:
            raise ValueError("Option chain pagination repeated a cursor.")
        seen.add(cursor)
        params["cursor"] = cursor
    else:
        raise ValueError("Option chain exceeded the bounded lookup window.")
    if not candidates:
        raise ValueError("No tradable standard contract with a verified sellout time.")
    _, strike, contract_id = min(candidates)
    instrument = option_contract(client, contract_id)
    if (instrument["symbol"] != symbol or instrument["option_type"] != side
            or instrument["expiration"] != expiration.isoformat() or Decimal(instrument["strike"]) != strike
            or not instrument.get("sellout_at")
            or datetime.fromisoformat(instrument["sellout_at"]) <= exit_at):
        raise ValueError("Contract terms changed during selection.")
    return {key: value for key, value in instrument.items() if key != "sellout_at"}
