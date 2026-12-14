"""Read-only Robinhood market inputs for the research and paper workflow."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import sleep
from zoneinfo import ZoneInfo

from .market_sessions import market_window
from .quant import earnings_history, normalize_daily_bars, technical_analysis

EASTERN = ZoneInfo("America/New_York")
EXTENDED_EXECUTION_WINDOWS = frozenset({"pre_market", "after_hours"})
EXTENDED_QUOTE_AGE = timedelta(seconds=30)
EXTENDED_TRADE_AGE = timedelta(seconds=60)
EXTENDED_MAX_SPREAD_PCT = Decimal("0.75")
EXTENDED_SLIPPAGE_BPS = Decimal("15")
EXTENDED_QUOTE_TOOL = "robinhood-trading:get_equity_quotes"
EXTENDED_BOOK_TOOL = "robinhood-trading:get_equity_price_book"


class ExtendedQuoteError(ValueError):
    """A specific extended-session requirement that could not be proved."""

    def __init__(self, code, category, message, *, observed=None, threshold=None):
        super().__init__(message)
        self.detail = {"code": code, "category": category, "message": message}
        if observed is not None:
            self.detail["observed"] = observed
        if threshold is not None:
            self.detail["threshold"] = threshold


def daily_bars(client, symbols, start):
    response = client.call("get_equity_historicals", {
        "symbols": symbols, "start_time": start.isoformat(), "interval": "day",
    })
    return {
        row["symbol"]: [dict(bar, date=bar["timestamp"][:10])
                        for bar in normalize_daily_bars(row.get("bars") or []) if not bar.get("interpolated")]
        for row in response.get("results") or [] if row
    }


def earnings_calendar(client, days=7):
    today = datetime.now(EASTERN).date()
    rows = client.call("get_earnings_calendar", {
        "start_date": today.isoformat(), "days": days, "filter": "high_market_cap",
    }).get("results") or []
    return [row for row in rows if row and (report := row.get("report")) and report.get("verified")
            and (report.get("date") or "") >= today.isoformat()
            and (row.get("eps") or {}).get("actual") is None]


def stock_analysis(client, symbol, *, now=None):
    now = now or datetime.now(timezone.utc)
    benchmarks = list(dict.fromkeys([symbol, "SPY"]))
    rows = daily_bars(client, benchmarks, now.astimezone(EASTERN).date() - timedelta(days=900))
    # Broker daily bars start at midnight UTC. Use the session close as their
    # availability time; skip synthetic and still-unavailable sessions.
    rows = {ticker: sorted((bar for bar in bars if datetime.fromisoformat(bar["timestamp"]) <= now),
                           key=lambda bar: bar["date"]) for ticker, bars in rows.items()}
    bars = rows.get(symbol, [])
    reports = client.call("get_earnings_results", {"symbol": symbol}).get("results") or []
    events = []
    for item in reports:
        if not item:
            continue
        report = item.get("report") or {}
        report_date, timing = report.get("date"), report.get("timing")
        if not report_date or timing not in {"am", "pm"} or not report.get("verified"):
            continue
        session = date.fromisoformat(report_date)
        release_bound = datetime.combine(session, time(9, 30) if timing == "am" else time(23, 59, 59), EASTERN)
        before = [bar for bar in bars if bar["date"] < report_date or timing == "pm" and bar["date"] == report_date]
        after = [bar for bar in bars if bar["date"] > report_date or timing == "am" and bar["date"] == report_date]
        eps = item.get("eps") or {}
        events.append({"release_at": release_bound.isoformat(), "eps_estimate": eps.get("estimate"),
                       "eps_actual": eps.get("actual"), "pre_close": before[-1]["close"] if before else None,
                       "pre_close_at": before[-1]["timestamp"] if before else None,
                       "post_close": after[0]["close"] if after else None,
                       "post_close_at": after[0]["timestamp"] if after else None})
    return {
        "symbol": symbol, "as_of": now.isoformat(),
        "technicals": technical_analysis(bars, as_of=now.isoformat()) if bars else None,
        "market_spy": technical_analysis(rows["SPY"], as_of=now.isoformat()) if rows.get("SPY") else None,
        "earnings_history": earnings_history(events, as_of=now.isoformat()),
        "earnings_reports": reports,
        "fundamentals": client.call("get_equity_fundamentals", {"symbols": [symbol]}),
        "notes": ["Historical earnings reaction uses regular-session closes and confirmed AM/PM timing.",
                  "Revenue consensus and historical option execution quotes are not supplied by this workflow.",
                  "Read dated public news and current portfolio exposure separately before validating a decision."],
    }


def displayed_equity_quote(row, symbol):
    quote = row.get("quote") or {}
    if quote.get("symbol") != symbol or quote.get("state") != "active":
        return None
    bid_at, ask_at = quote.get("venue_bid_time"), quote.get("venue_ask_time")
    if bid_at and ask_at:
        return {"instrument_id": symbol, "bid": quote.get("bid_price"), "ask": quote.get("ask_price"),
                "as_of": min(bid_at, ask_at), "source": "Robinhood displayed equity quote"}
    return None


def _extended_stamp(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is not None:
            return instant
    except (TypeError, ValueError):
        pass
    raise ExtendedQuoteError("extended_quote_provenance", "liquidity", "Extended-hours evidence needs complete, timezone-aware timestamps.")


def _extended_price(value):
    try:
        price = Decimal(str(value))
        if price.is_finite() and Decimal("0.000001") <= price < Decimal("1e14") and price.as_tuple().exponent >= -12:
            return price
    except (InvalidOperation, TypeError, ValueError):
        pass
    raise ExtendedQuoteError("extended_quote_provenance", "liquidity", "Extended-hours evidence needs positive prices and displayed sizes.")


def _extended_window(now, *, executable):
    window = market_window(now)
    name = window.name if window else None
    supported = EXTENDED_EXECUTION_WINDOWS if executable else EXTENDED_EXECUTION_WINDOWS | {"overnight"}
    if name not in supported:
        raise ExtendedQuoteError("extended_window_unavailable", "timing",
                                 "The current session has no supported extended-hours paper execution window." if executable
                                 else "The current session has no supported extended-hours quote window.",
                                 observed={"session": name}, threshold={"supported_sessions": sorted(supported)})
    return window


def _day_value(day):
    return day.isoformat() if isinstance(day, date) else day


def extended_equity_terms(quote, now, *, executable):
    """Validate and retain the timestamps and exact two-feed evidence for a stock quote."""
    window = _extended_window(now, executable=executable)
    evidence = quote.get("extended_market")
    if (not isinstance(evidence, dict) or evidence.get("session") != window.name
            or evidence.get("trading_day") != _day_value(window.trading_day)
            or evidence.get("quote_state") != "active" or evidence.get("quote_source") != EXTENDED_QUOTE_TOOL):
        raise ExtendedQuoteError("extended_quote_provenance", "liquidity",
                                 "Extended-hours execution needs active official quotes from the current session.")
    if executable and evidence.get("book_source") != EXTENDED_BOOK_TOOL:
        raise ExtendedQuoteError("extended_depth_missing", "liquidity", "Executable displayed stock depth is unavailable for the current extended session.")
    bid, ask = (_extended_price(quote.get(key)) for key in ("bid", "ask"))
    if ask < bid:
        raise ExtendedQuoteError("extended_crossed_quote", "liquidity", "The official extended-hours bid and ask are crossed.")
    trade = _extended_price(evidence.get("non_regular_trade_price"))
    stamp_limits = {"bid_as_of": EXTENDED_QUOTE_AGE, "ask_as_of": EXTENDED_QUOTE_AGE,
                    "non_regular_trade_as_of": EXTENDED_TRADE_AGE}
    if executable:
        stamp_limits["book_as_of"] = EXTENDED_QUOTE_AGE
    stamps = {}
    for key, maximum_age in stamp_limits.items():
        instant = _extended_stamp(evidence.get(key))
        age = now - instant
        if not (window.start <= instant < window.end and timedelta(0) <= age <= maximum_age):
            raise ExtendedQuoteError("extended_quote_stale", "stale", "An extended-hours quote, trade or depth observation is stale, future-dated, or from another session.",
                                     observed={"field": key, "age_seconds": age.total_seconds()},
                                     threshold={"maximum_age_seconds": maximum_age.total_seconds(), "session": window.name})
        stamps[key] = instant
    price_stamps = [stamps[key] for key in ("bid_as_of", "ask_as_of")]
    if executable:
        price_stamps.append(stamps["book_as_of"])
    if _extended_stamp(quote.get("as_of")) != min(price_stamps):
        raise ExtendedQuoteError("extended_quote_provenance", "liquidity", "Quote time must match its oldest bid, ask, or displayed depth observation.")
    checked = {"session": window.name, "trading_day": _day_value(window.trading_day),
               "quote_source": EXTENDED_QUOTE_TOOL, "quote_state": "active", "non_regular_trade_price": str(trade),
               **{key: instant.isoformat() for key, instant in stamps.items()}}
    if executable:
        if (_extended_price(evidence.get("book_bid")) != bid or _extended_price(evidence.get("book_ask")) != ask
                or any(_extended_price(evidence.get(f"book_{side}_size")) != _extended_price(quote.get(f"{side}_size"))
                       for side in ("bid", "ask"))):
            raise ExtendedQuoteError("extended_depth_mismatch", "liquidity", "Official bid or ask does not match the displayed book's top prices and sizes.")
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        if spread > EXTENDED_MAX_SPREAD_PCT:
            raise ExtendedQuoteError("extended_spread", "liquidity", "Extended-hours spread exceeds the paper limit.",
                                     observed={"spread_pct": str(spread)}, threshold={"maximum_spread_pct": str(EXTENDED_MAX_SPREAD_PCT)})
        checked.update(book_source=EXTENDED_BOOK_TOOL, book_bid=str(bid), book_ask=str(ask),
                       book_bid_size=str(_extended_price(quote["bid_size"])), book_ask_size=str(_extended_price(quote["ask_size"])))
    return checked


def quote_observation_time(stamps, clock, *, wait_for_clock=False):
    """Wait out at most two seconds of provider skew without modifying evidence."""
    now = clock()
    ahead = (max(stamps) - now).total_seconds()
    if wait_for_clock and 0 < ahead <= 2:
        sleep(ahead)
        return clock()
    return now


def _observed_extended_stock(client, symbol, window, *, depth, clock, wait_for_clock=False):
    response = client.call("get_equity_quotes", {"symbols": [symbol]})
    raw = next((row.get("quote") for row in response.get("results") or [] if isinstance(row, dict)
                and isinstance(row.get("quote"), dict) and row["quote"].get("symbol") == symbol), None)
    if raw is None or raw.get("state") != "active" or raw.get("has_traded") is False:
        raise ExtendedQuoteError("extended_quote_provenance", "liquidity", "The official feed has no active extended-hours stock quote.")
    evidence = {"session": window.name, "trading_day": _day_value(window.trading_day),
                "quote_source": EXTENDED_QUOTE_TOOL, "quote_state": raw["state"],
                "bid_as_of": raw.get("venue_bid_time"), "ask_as_of": raw.get("venue_ask_time"),
                "non_regular_trade_as_of": raw.get("venue_last_non_reg_trade_time"),
                "non_regular_trade_price": raw.get("last_non_reg_trade_price")}
    stamps = [_extended_stamp(evidence[key]) for key in ("bid_as_of", "ask_as_of")]
    quote = {"instrument_id": symbol, "bid": raw.get("bid_price"), "ask": raw.get("ask_price"),
             "as_of": min(stamps).isoformat(), "source": "Robinhood extended-hours displayed equity quote",
             "extended_market": evidence}
    timing = stamps + [_extended_stamp(evidence["non_regular_trade_as_of"])]
    checked_at = quote_observation_time(timing, clock, wait_for_clock=wait_for_clock)
    quote["extended_market"] = extended_equity_terms(quote, checked_at, executable=False)
    if not depth:
        return quote
    response = client.call("get_equity_price_book", {"symbols": [symbol]})
    book = next((row for row in response.get("books") or [] if isinstance(row, dict) and row.get("symbol") == symbol), None)
    if not book or not book.get("bids") or not book.get("asks"):
        code = "extended_depth_unavailable" if response.get("errors") else "extended_depth_missing"
        raise ExtendedQuoteError(code, "liquidity", "Executable displayed stock depth is unavailable for the current extended session.")
    bid, ask = book["bids"][0], book["asks"][0]
    if not isinstance(bid, dict) or not isinstance(ask, dict):
        raise ExtendedQuoteError("extended_depth_missing", "liquidity", "Official depth did not include two valid top levels.")
    evidence.update(book_source=EXTENDED_BOOK_TOOL, book_as_of=book.get("updated_at"), book_bid=bid.get("price"),
                    book_ask=ask.get("price"), book_bid_size=bid.get("quantity"), book_ask_size=ask.get("quantity"))
    stamps.append(_extended_stamp(evidence["book_as_of"]))
    quote.update(bid_size=str(bid.get("quantity")), ask_size=str(ask.get("quantity")),
                 as_of=min(stamps).isoformat(), source="Robinhood matched extended-hours equity quote and displayed depth",
                 extended_market=evidence)
    checked_at = quote_observation_time(timing + stamps, clock, wait_for_clock=wait_for_clock)
    quote["extended_market"] = extended_equity_terms(quote, checked_at, executable=True)
    return quote


def observed_quote(client, instrument, *, depth=False, allow_extended=False, now=None):
    """Normalize displayed market quotes; the paper book enforces execution rules."""
    if allow_extended:
        clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
        current = clock()
        window = market_window(current)
        if not window or window.name != "regular":
            if instrument["kind"] != "stock":
                raise ExtendedQuoteError("extended_instrument", "timing", "Options require a verified regular-session quote for paper execution.")
            window = _extended_window(current, executable=depth)
            return _observed_extended_stock(client, instrument["symbol"], window, depth=depth, clock=clock,
                                            wait_for_clock=now is None)
    if instrument["kind"] == "stock":
        identity = instrument["symbol"]
        if depth:
            response = client.call("get_equity_price_book", {"symbols": [identity]})
            for book in response.get("books") or []:
                if book and book.get("symbol") == identity and book.get("bids") and book.get("asks"):
                    bid, ask = book["bids"][0], book["asks"][0]
                    return {"instrument_id": identity, "bid": bid["price"], "ask": ask["price"],
                            "bid_size": bid["quantity"], "ask_size": ask["quantity"],
                            "as_of": book["updated_at"], "source": "Robinhood displayed equity order book"}
            raise ValueError("The official feed did not return displayed stock liquidity.")
        response = client.call("get_equity_quotes", {"symbols": [identity]})
        for row in response.get("results") or []:
            if row and (quote := displayed_equity_quote(row, identity)):
                return quote
    else:
        identity = instrument["contract_id"]
        response = client.call("get_option_quotes", {"instrument_ids": [identity]})
        for row in response.get("results") or []:
            quote = row.get("quote") or {}
            if quote.get("instrument_id") == identity:
                return {"instrument_id": identity, "bid": quote.get("bid_price"),
                        "ask": quote.get("ask_price"), "bid_size": quote.get("bid_size"),
                        "ask_size": quote.get("ask_size"), "as_of": quote.get("updated_at"),
                        "source": "Robinhood displayed option quote", "implied_volatility": quote.get("implied_volatility")}
    raise ValueError("The official feed did not return a usable quote for that instrument.")


def option_contract(client, contract_id):
    data = client.call("get_option_instruments", {"ids": contract_id})
    rows = data.get("instruments") or []
    match = next((row for row in rows if row and row.get("id") == contract_id), None)
    if not match or match.get("underlying_type") != "equity" or match.get("state") != "active" or match.get("tradability") != "tradable":
        raise ValueError("The option must be a currently tradable equity contract.")
    if match.get("trade_value_multiplier") is None or float(match["trade_value_multiplier"]) != 100:
        raise ValueError("Adjusted options are outside the paper execution model.")
    return {"kind": "option", "symbol": match["chain_symbol"], "contract_id": contract_id,
            "option_type": match["type"], "strike": match["strike_price"],
            "expiration": match["expiration_date"], "multiplier": 100, "sellout_at": match.get("sellout_datetime")}
