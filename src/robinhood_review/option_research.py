"""Bounded read-only option snapshots for earnings research before a proposal.

These are observed research inputs, never orders or permission to fill. The
guarded entry path must reselect the contract and refresh executable pricing.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
from time import monotonic

from .codex_mcp import CodexMcpError
from .market import displayed_equity_quote, observed_quote, quote_observation_time
from .market_sessions import EASTERN, in_regular_session, regular_close
from .paper_policy import OPTION_FEE, SLIPPAGE_BPS, choose_option


VERSION = "earnings-option-research-v1"
MAX_CANDIDATES = 4
MAX_REQUESTS = 28
QUOTE_SECONDS = 120
READ_TOOLS = frozenset({"get_equity_quotes", "get_option_chains", "get_option_instruments", "get_option_quotes", "search"})


class ResearchUnavailable(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _now():
    return datetime.now(timezone.utc)


def _instant(raw):
    stamp = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Option research needs zoned timestamps.")
    return stamp.astimezone(timezone.utc)


def _decimal(raw, *, minimum=Decimal(0)):
    if isinstance(raw, bool):
        raise ValueError("A numerical quote value is required.")
    value = Decimal(str(raw))
    if not value.is_finite() or value <= minimum:
        raise ValueError("Positive finite quote values are required.")
    return value


class _Reader:
    def __init__(self, client, *, deadline, check, clock, errors):
        self.client, self.deadline, self.check, self.clock = client, deadline, check, clock
        self.errors, self.cache, self.count = errors, {}, 0

    def key(self, tool, arguments):
        return tool, json.dumps(arguments, sort_keys=True)

    def call(self, tool, arguments):
        self.check()  # LostLease deliberately propagates, including on cache reads.
        if not in_regular_session(self.clock()):
            raise ResearchUnavailable("options_require_regular_session")
        timeout = getattr(self.client, "timeout", 20)
        # Preserve one request and its time allowance for observed premiums,
        # rather than exhausting the budget while walking later chains.
        headroom = timeout + 8 if tool == "get_option_quotes" else 2 * timeout + 8
        if monotonic() + headroom >= self.deadline:
            raise ResearchUnavailable("option_research_deadline")
        if tool not in READ_TOOLS:
            raise ValueError("Option research attempted a nonallowlisted read.")
        if any(len(arguments.get(key, [])) > 20 for key in ("symbols", "instrument_ids")):
            raise ValueError("Option research quote batches cannot exceed 20.")
        key = self.key(tool, arguments)
        if key in self.cache:
            return self.cache[key]
        request_limit = MAX_REQUESTS if tool == "get_option_quotes" else MAX_REQUESTS - 1
        if self.count >= request_limit:
            raise ResearchUnavailable("option_research_request_limit")
        self.count += 1
        try:
            result = self.client.call(tool, arguments)
        except self.errors as exc:
            timed_out = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            raise ResearchUnavailable("option_read_timeout" if timed_out else "option_read_unavailable") from None
        if not isinstance(result, dict):
            raise ResearchUnavailable("option_response_invalid")
        self.cache[key] = result
        return result

    def observation_time(self, stamps):
        self.check()
        if monotonic() >= self.deadline:
            raise ResearchUnavailable("option_research_deadline")
        checked_at = quote_observation_time(stamps, self.clock, wait_for_clock=self.clock is _now)
        # A bounded clock wait cannot extend the research lease or deadline.
        self.check()
        if monotonic() >= self.deadline:
            raise ResearchUnavailable("option_research_deadline")
        return _instant(checked_at)


class _QuoteBatch:
    """Reuse the existing normalizer over an actually observed batch response."""
    def __init__(self, response):
        self.response = response

    def call(self, tool, arguments):
        if tool != "get_option_quotes":
            raise ValueError("Unexpected quote normalization request.")
        return self.response


def _fresh(quote, now, *, depth=False):
    stamp = _instant(quote["as_of"])
    age = (now - stamp).total_seconds()
    if not (in_regular_session(now) and in_regular_session(stamp)
            and now.astimezone(EASTERN).date() == stamp.astimezone(EASTERN).date()):
        raise ResearchUnavailable("option_quote_session_mismatch")
    if not 0 <= age <= QUOTE_SECONDS:
        raise ResearchUnavailable("option_quote_stale_or_future")
    bid, ask = _decimal(quote["bid"]), _decimal(quote["ask"])
    if bid > ask:
        raise ResearchUnavailable("option_quote_crossed")
    if depth:
        sizes = [Decimal(str(quote[key])) for key in ("bid_size", "ask_size")]
        if any(not value.is_finite() or value < 1 for value in sizes):
            raise ResearchUnavailable("option_quote_insufficient_depth")
    return bid, ask, stamp


def _quote_expiry(stamp):
    local = stamp.astimezone(EASTERN)
    close = datetime.combine(local.date(), regular_close(local.date()), EASTERN).astimezone(timezone.utc)
    return min(stamp + timedelta(seconds=QUOTE_SECONDS), close).isoformat()


def _terms(instrument, quote, sellout_at, now, exit_at):
    bid, ask, stamp = _fresh(quote, now, depth=True)
    iv, strike = _decimal(quote["implied_volatility"]), _decimal(instrument["strike"])
    expiration_day = date.fromisoformat(instrument["expiration"])
    close = regular_close(expiration_day)
    if close is None or instrument["multiplier"] != 100:
        raise ResearchUnavailable("option_contract_invalid")
    expires = datetime.combine(expiration_day, close, EASTERN).astimezone(timezone.utc)
    sellout = _instant(sellout_at)
    if now >= expires or not exit_at < sellout <= expires or exit_at > expires:
        raise ResearchUnavailable("option_exit_or_expiration_invalid")
    spread = (ask - bid) / ((ask + bid) / 2) * 100
    if spread > 10:
        raise ResearchUnavailable("option_spread_exceeds_entry_limit")
    entry_price = (ask * (1 + SLIPPAGE_BPS / 10000)).quantize(Decimal(".000001"), rounding=ROUND_CEILING)
    exit_price = (bid * (1 - SLIPPAGE_BPS / 10000)).quantize(Decimal(".000001"), rounding=ROUND_FLOOR)
    debit, proceeds = entry_price * 100 + OPTION_FEE, exit_price * 100 - OPTION_FEE
    maximum_loss = debit + OPTION_FEE
    breakeven = strike + maximum_loss / 100 if instrument["option_type"] == "call" else strike - maximum_loss / 100
    return {"status": "observed", "instrument": instrument, "quote_as_of": stamp.isoformat(),
            "quote_expires_at": _quote_expiry(stamp),
            "expiration_at": expires.isoformat(), "sellout_at": sellout.isoformat(),
            "bid": str(bid), "ask": str(ask), "bid_size": str(quote["bid_size"]), "ask_size": str(quote["ask_size"]),
            "implied_volatility": str(iv), "spread_pct": str(spread), "maximum_spread_pct": 10,
            "modeled_entry_debit_per_contract": str(debit), "modeled_exit_credit_at_current_bid": str(proceeds),
            "modeled_round_trip_cost_at_unchanged_quote": str(debit - proceeds),
            "modeled_maximum_loss_per_contract": str(maximum_loss),
            "expiration_underlying_breakeven": str(breakeven) if breakeven >= 0 else None,
            "costs": {"multiplier": 100, "fee_per_contract_per_side": str(OPTION_FEE),
                      "slippage_bps_per_side": str(SLIPPAGE_BPS)},
            "source": "Official read-only Robinhood contract listing and displayed option quote",
            "execution_refresh_required": True}


def earnings_options_context(client, rows, *, now, deadline, check=lambda: None, clock=_now):
    """Return explicit option availability for every row, with at most four candidates and 28 reads."""
    from .job_workflows import WorkflowError

    current = _instant(clock())
    contexts, eligible = {}, []
    for ticker, row in rows.items():
        sides = [side for side in ("call", "put") if side in row.get("allowed_strategies", [])]
        context = {"version": VERSION, "observed_at": current.isoformat(), "status": "not_applicable",
                   "reason": "option_strategies_not_allowed", "sides": {},
                   "limitations": "Research snapshot only. Quotes expire and can change during analysis. Entry always reselects and reprices. "
                                  "Expiration breakeven is not a forecast for the planned earlier exit. No historical option quotes are reconstructed."}
        contexts[ticker] = context
        if row.get("trade_kind") != "earnings" or not sides:
            continue
        context.update(status="unavailable", reason="options_require_regular_session")
        if (not in_regular_session(current) or not in_regular_session(now)
                or current.astimezone(EASTERN).date() != now.astimezone(EASTERN).date()):
            continue
        if len(eligible) >= MAX_CANDIDATES:
            context["reason"] = "option_research_candidate_limit"
            continue
        context["sides"] = {side: {"status": "unavailable", "reason": "option_research_not_completed"} for side in sides}
        eligible.append(ticker)
    if not eligible:
        return contexts
    reader = _Reader(client, deadline=deadline, check=check, clock=clock,
                     errors=(CodexMcpError, WorkflowError, OSError))
    try:
        stocks = reader.call("get_equity_quotes", {"symbols": eligible})
    except ResearchUnavailable as exc:
        for ticker in eligible:
            context = contexts[ticker]
            context.update(reason=exc.code, read_requests=reader.count)
            for side in context["sides"].values():
                side["reason"] = exc.code
        return contexts
    stock_quotes = {}
    stock_rows = stocks.get("results")
    if not isinstance(stock_rows, list):
        stock_rows = []
    for raw in stock_rows:
        if isinstance(raw, dict) and isinstance(raw.get("quote"), dict) and (symbol := raw["quote"].get("symbol")) in eligible:
            stock_quotes[symbol] = raw
    selected = []
    for ticker in eligible:
        context, row = contexts[ticker], rows[ticker]
        try:
            raw = stock_quotes.get(ticker)
            quote = displayed_equity_quote(raw, ticker) if raw else None
            if quote is None:
                raise ResearchUnavailable("underlying_quote_missing")
            # Validate both venue timestamps independently. A fresh bid must
            # not hide an ask from the future or from another session.
            stamps = [_instant(raw["quote"][key]) for key in ("venue_bid_time", "venue_ask_time")]
            checked_at = reader.observation_time(stamps)
            for stamp in stamps:
                bid, ask, _ = _fresh({**quote, "as_of": stamp}, checked_at)
            stamp = min(stamps)
            spot = (bid + ask) / 2
            exit_at = _instant(row["window"]["exit_after"])
            if exit_at <= _instant(clock()):
                raise ResearchUnavailable("planned_option_exit_closed")
            context["underlying_reference"] = {"price": str(spot), "as_of": stamp.isoformat(),
                                                "expires_at": _quote_expiry(stamp)}
        except ResearchUnavailable as exc:
            context["reason"] = exc.code.replace("option_quote", "underlying_quote")
            for side in context["sides"].values():
                side["reason"] = context["reason"]
            continue
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            context["reason"] = "underlying_or_exit_data_invalid"
            for side in context["sides"].values():
                side["reason"] = context["reason"]
            continue
        for side in context["sides"]:
            try:
                instrument = choose_option(reader, ticker, side, spot, exit_at)
                detail = reader.cache.get(reader.key("get_option_instruments", {"ids": instrument["contract_id"]}), {})
                official = next((raw for raw in detail.get("instruments") or [] if raw.get("id") == instrument["contract_id"]), {})
                selected.append((ticker, side, instrument, official.get("sellout_datetime"), exit_at))
            except ResearchUnavailable as exc:
                context["sides"][side]["reason"] = exc.code
            except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
                context["sides"][side]["reason"] = "eligible_standard_contract_unavailable"
    if selected:
        try:
            response = reader.call("get_option_quotes", {"instrument_ids": [item[2]["contract_id"] for item in selected]})
            batch = _QuoteBatch(response)
        except ResearchUnavailable as exc:
            for ticker, side, *_ in selected:
                contexts[ticker]["sides"][side]["reason"] = exc.code
        else:
            for ticker, side, instrument, sellout, exit_at in selected:
                try:
                    quote = observed_quote(batch, instrument, depth=True)
                    checked_at = reader.observation_time([_instant(quote["as_of"])])
                    contexts[ticker]["sides"][side] = _terms(instrument, quote, sellout, checked_at, exit_at)
                except ResearchUnavailable as exc:
                    contexts[ticker]["sides"][side]["reason"] = exc.code
                except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
                    contexts[ticker]["sides"][side]["reason"] = "option_quote_missing_or_invalid"
    for ticker in eligible:
        context = contexts[ticker]
        available = sum(side["status"] == "observed" for side in context["sides"].values())
        context.update(observed_at=_instant(clock()).isoformat(), read_requests=reader.count)
        if available:
            context.update(status="observed" if available == len(context["sides"]) else "partial", reason=None)
        elif context["reason"] == "options_require_regular_session":
            context["reason"] = "no_eligible_fresh_option_snapshot"
    return contexts
