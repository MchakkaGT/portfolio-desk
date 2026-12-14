from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from robinhood_review.codex_mcp import CodexMcpError
from robinhood_review.jobs import LostLease
from robinhood_review.option_research import MAX_REQUESTS, earnings_options_context
from robinhood_review.paper_decisions import _json_public


NOW = datetime.fromisoformat("2026-12-01T10:30:00-05:00")


class _ClockMeta(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime)


def observed_clock(clock):
    class ClockDateTime(datetime, metaclass=_ClockMeta):
        @classmethod
        def now(cls, zone):
            return clock().astimezone(zone)
    return ClockDateTime


def rows(symbols=("XYZ",)):
    return {symbol: {"trade_kind": "earnings", "allowed_strategies": ["shares", "call", "put", "pass"],
                     "window": {"exit_after": "2026-12-02T10:30:00-05:00"}} for symbol in symbols}


class OptionFeed:
    timeout = .01

    def __init__(self):
        self.calls = []
        self.quote_at = NOW - timedelta(seconds=1)
        self.quote_changes = {}
        self.fail_tool = None
        self.expiration = "2026-12-04"
        self.multiplier = "100"
        self.paginate_symbol = None

    def instrument(self, symbol, side):
        return {"id": symbol + "-" + side, "chain_id": "chain-" + symbol, "chain_symbol": symbol,
                "type": side, "expiration_date": self.expiration, "underlying_type": "equity", "state": "active",
                "tradability": "tradable", "trade_value_multiplier": self.multiplier, "strike_price": "100",
                "sellout_datetime": self.expiration + "T15:00:00-05:00"}

    def call(self, tool, args):
        self.calls.append((tool, deepcopy(args)))
        if tool == self.fail_tool:
            raise CodexMcpError("Codex MCP timed out during the read.")
        if tool == "get_equity_quotes":
            return {"results": [{"quote": {"symbol": symbol, "state": "active", "bid_price": "99.90",
                                           "ask_price": "100.10", "venue_bid_time": self.quote_at.isoformat(),
                                           "venue_ask_time": self.quote_at.isoformat()}} for symbol in args["symbols"]]}
        if tool == "get_option_chains":
            symbol = args["underlying_symbol"]
            return {"chains": [{"id": "chain-" + symbol, "symbol": symbol, "can_open_position": True,
                                "settle_on_open": False, "trade_value_multiplier": self.multiplier,
                                "cash_component": None, "underlying_instruments": [{"symbol": symbol}],
                                "expiration_dates": [self.expiration]}]}
        if tool == "get_option_instruments":
            if "ids" in args:
                symbol, side = args["ids"].rsplit("-", 1)
                return {"instruments": [self.instrument(symbol, side)]}
            symbol = args["chain_id"][len("chain-"):]
            if symbol == self.paginate_symbol:
                return {"instruments": [], "next": str(int(args.get("cursor", "0")) + 1)}
            return {"instruments": [self.instrument(symbol, args["type"])]}
        if tool == "get_option_quotes":
            result = []
            for identity in args["instrument_ids"]:
                quote = {"instrument_id": identity, "bid_price": "4.90", "ask_price": "5.00",
                         "bid_size": 20, "ask_size": 30, "updated_at": self.quote_at.isoformat(),
                         "implied_volatility": ".4"}
                quote.update(self.quote_changes.get(identity, {}))
                result.append({"quote": quote})
            return {"results": result}
        raise AssertionError(f"Unexpected broker tool {tool}")


class OptionResearchTests(unittest.TestCase):
    def run_context(self, feed=None, inputs=None, *, now=NOW, clock=None, deadline=None, check=None):
        return earnings_options_context(feed or OptionFeed(), inputs or rows(), now=now,
                                        clock=clock or (lambda: now), deadline=deadline or monotonic() + 60,
                                        check=check or (lambda: None))

    def test_fresh_standard_call_and_put_share_batched_observed_quotes(self):
        feed, check = OptionFeed(), Mock()
        result = self.run_context(feed, check=check)["XYZ"]
        self.assertEqual(result["status"], "observed")
        self.assertEqual(set(result["sides"]), {"call", "put"})
        call, put = result["sides"]["call"], result["sides"]["put"]
        self.assertEqual(call["instrument"]["option_type"], "call")
        self.assertEqual(put["instrument"]["option_type"], "put")
        self.assertEqual(Decimal(call["modeled_entry_debit_per_contract"]), Decimal("500.90"))
        self.assertEqual(Decimal(call["modeled_maximum_loss_per_contract"]), Decimal("501.55"))
        self.assertEqual(Decimal(call["expiration_underlying_breakeven"]), Decimal("105.0155"))
        self.assertEqual(Decimal(put["expiration_underlying_breakeven"]), Decimal("94.9845"))
        self.assertTrue(call["execution_refresh_required"])
        self.assertEqual(call["quote_expires_at"], (feed.quote_at + timedelta(seconds=120)).astimezone(timezone.utc).isoformat())
        batches = [args["instrument_ids"] for tool, args in feed.calls if tool == "get_option_quotes"]
        self.assertEqual(batches, [["XYZ-call", "XYZ-put"]])
        self.assertEqual(sum(tool == "get_option_chains" for tool, _ in feed.calls), 1)
        self.assertGreaterEqual(check.call_count, len(feed.calls))
        self.assertLess(len(json.dumps(_json_public({"options": result}))), 8000)

    def test_stale_future_crossed_missing_depth_and_iv_are_explicit(self):
        cases = [({"updated_at": (NOW - timedelta(seconds=121)).isoformat()}, "option_quote_stale_or_future"),
                 ({"updated_at": (NOW + timedelta(seconds=1)).isoformat()}, "option_quote_stale_or_future"),
                 ({"bid_price": "5.10"}, "option_quote_crossed"),
                 ({"ask_size": 0}, "option_quote_insufficient_depth"),
                 ({"implied_volatility": None}, "option_quote_missing_or_invalid"),
                 ({"bid_price": "3"}, "option_spread_exceeds_entry_limit")]
        for changes, reason in cases:
            with self.subTest(changes=changes):
                feed = OptionFeed()
                feed.quote_changes["XYZ-call"] = changes
                result = self.run_context(feed)["XYZ"]
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["sides"]["call"], {"status": "unavailable", "reason": reason})
                self.assertEqual(result["sides"]["put"]["status"], "observed")

    def test_empty_quotes_are_unavailable_without_fabricated_prices(self):
        feed = OptionFeed()
        original = feed.call
        feed.call = lambda tool, args: {"results": []} if tool == "get_option_quotes" else original(tool, args)
        result = self.run_context(feed)["XYZ"]
        self.assertEqual(result["status"], "unavailable")
        for side in result["sides"].values():
            self.assertEqual(side["reason"], "option_quote_missing_or_invalid")
            self.assertNotIn("ask", side)

    def test_missing_or_future_underlying_leg_prevents_atm_contract_selection(self):
        for raw_quote, reason in ((None, "underlying_quote_missing"),
                                  ({"venue_ask_time": (NOW + timedelta(seconds=1)).isoformat()},
                                   "underlying_quote_stale_or_future")):
            with self.subTest(raw_quote=raw_quote):
                feed = OptionFeed(); original = feed.call
                def call(tool, args):
                    result = original(tool, args)
                    if tool == "get_equity_quotes":
                        if raw_quote is None:
                            result["results"] = []
                        else:
                            result["results"][0]["quote"].update(raw_quote)
                    return result
                feed.call = call
                result = self.run_context(feed)["XYZ"]
                self.assertEqual(result["reason"], reason)
                self.assertEqual([tool for tool, _ in feed.calls], ["get_equity_quotes"])

    def test_nonlist_underlying_response_is_unavailable(self):
        feed = OptionFeed()
        feed.call = lambda tool, args: {"results": 7}
        result = self.run_context(feed)["XYZ"]
        self.assertEqual(result["reason"], "underlying_quote_missing")

    def test_nonregular_session_and_disallowed_options_make_no_reads(self):
        feed = OptionFeed()
        result = self.run_context(feed, now=NOW.replace(hour=18))["XYZ"]
        self.assertEqual(result["reason"], "options_require_regular_session")
        self.assertEqual(feed.calls, [])
        market = rows(); market["XYZ"].update(trade_kind="market", allowed_strategies=["shares", "pass"])
        self.assertEqual(self.run_context(feed, market)["XYZ"]["status"], "not_applicable")
        self.assertEqual(feed.calls, [])

    def test_deadline_and_provider_timeout_do_not_retry_or_lose_other_assets(self):
        feed = OptionFeed()
        result = self.run_context(feed, deadline=monotonic() - 1)["XYZ"]
        self.assertEqual(result["reason"], "option_research_deadline")
        self.assertEqual(feed.calls, [])
        feed.fail_tool = "get_option_quotes"
        result = self.run_context(feed)["XYZ"]
        self.assertEqual(result["sides"]["call"]["reason"], "option_read_timeout")
        self.assertEqual(sum(tool == "get_option_quotes" for tool, _ in feed.calls), 1)
        disconnected = OptionFeed()
        disconnected.call = Mock(side_effect=OSError("Read transport disconnected"))
        self.assertEqual(self.run_context(disconnected)["XYZ"]["reason"], "option_read_unavailable")
        self.assertEqual(disconnected.call.call_count, 1)

    def test_expired_or_adjusted_contracts_are_not_priced(self):
        for key, value in (("expiration", "2026-11-27"), ("multiplier", "50")):
            with self.subTest(key=key):
                feed = OptionFeed(); setattr(feed, key, value)
                result = self.run_context(feed)["XYZ"]
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["sides"]["call"]["reason"], "eligible_standard_contract_unavailable")
                self.assertFalse(any(tool == "get_option_quotes" for tool, _ in feed.calls))

    def test_request_limit_retains_a_quote_slot_for_already_selected_contracts(self):
        feed = OptionFeed(); feed.paginate_symbol = "BAD"
        result = self.run_context(feed, rows(("XYZ", "BAD", "LAST")))
        self.assertEqual(result["XYZ"]["status"], "observed")
        self.assertLessEqual(len(feed.calls), MAX_REQUESTS)
        self.assertEqual(feed.calls[-1][0], "get_option_quotes")
        self.assertTrue(any(side["reason"] == "option_research_request_limit" for side in result["LAST"]["sides"].values()))

    def test_lost_lease_stops_before_any_broker_call(self):
        feed = OptionFeed()
        def lost():
            raise LostLease("Fixture lease expired.")
        with self.assertRaises(LostLease):
            self.run_context(feed, check=lost)
        self.assertEqual(feed.calls, [])

    def test_lost_lease_during_chain_lookup_propagates_without_another_read(self):
        feed = OptionFeed()
        def lost_after_anchor():
            if feed.calls:
                raise LostLease("Fixture lease expired during lookup.")
        with self.assertRaises(LostLease):
            self.run_context(feed, check=lost_after_anchor)
        self.assertEqual([tool for tool, _ in feed.calls], ["get_equity_quotes"])

    def test_quote_expiry_is_bounded_by_session_close(self):
        now = NOW.replace(hour=15, minute=59, second=30)
        feed = OptionFeed(); feed.quote_at = now - timedelta(seconds=10)
        result = self.run_context(feed, now=now)["XYZ"]["sides"]["call"]
        self.assertEqual(result["quote_expires_at"], "2026-12-01T21:00:00+00:00")

    def test_default_clock_waits_for_small_underlying_and_option_skew_without_rewriting_quotes(self):
        for future_underlying in (True, False):
            with self.subTest(future_underlying=future_underlying):
                feed = OptionFeed()
                current = [NOW]
                future = NOW + timedelta(seconds=1 if future_underlying else 2)
                if future_underlying:
                    feed.quote_at = future
                else:
                    feed.quote_changes = {f"XYZ-{side}": {"updated_at": future.isoformat()} for side in ("call", "put")}
                original = deepcopy(feed.quote_changes)
                def advance(seconds):
                    current[0] += timedelta(seconds=seconds)
                with patch("robinhood_review.option_research.datetime", observed_clock(lambda: current[0])), \
                        patch("robinhood_review.market.sleep", side_effect=advance) as wait:
                    result = earnings_options_context(feed, rows(), now=NOW, deadline=monotonic() + 60)["XYZ"]
                self.assertEqual(result["status"], "observed")
                wait.assert_called_once_with(1 if future_underlying else 2)
                for side in result["sides"].values():
                    self.assertEqual(side["quote_as_of"], future.astimezone(timezone.utc).isoformat())
                    self.assertEqual(side["quote_expires_at"], (future + timedelta(seconds=120)).astimezone(timezone.utc).isoformat())
                self.assertEqual(feed.quote_changes, original)
                self.assertEqual(feed.quote_at, future if future_underlying else NOW - timedelta(seconds=1))

    def test_large_skew_and_explicit_historical_clocks_never_wait(self):
        for default_clock, future_underlying in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(default_clock=default_clock, future_underlying=future_underlying):
                feed = OptionFeed()
                future = NOW + timedelta(seconds=3 if default_clock else 1)
                if future_underlying:
                    feed.quote_at = future
                else:
                    feed.quote_changes = {f"XYZ-{side}": {"updated_at": future.isoformat()} for side in ("call", "put")}
                with patch("robinhood_review.option_research.datetime", observed_clock(lambda: NOW)), \
                        patch("robinhood_review.market.sleep") as wait:
                    kwargs = {} if default_clock else {"clock": lambda: NOW}
                    result = earnings_options_context(feed, rows(), now=NOW, deadline=monotonic() + 60, **kwargs)["XYZ"]
                self.assertEqual(result["status"], "unavailable")
                wait.assert_not_called()
                for side in result["sides"].values():
                    self.assertEqual(side["reason"], "underlying_quote_stale_or_future" if future_underlying else "option_quote_stale_or_future")

    def test_clock_wait_cannot_extend_the_research_lease_or_deadline(self):
        for expired in ("lease", "deadline"):
            with self.subTest(expired=expired):
                feed = OptionFeed(); feed.quote_at = NOW + timedelta(seconds=1)
                current, elapsed = [NOW], [100]
                def advance(seconds):
                    current[0] += timedelta(seconds=seconds)
                    elapsed[0] = 161
                def check():
                    if expired == "lease" and current[0] > NOW:
                        raise LostLease("Fixture lease expired during the clock wait.")
                with patch("robinhood_review.option_research.datetime", observed_clock(lambda: current[0])), \
                        patch("robinhood_review.option_research.monotonic", side_effect=lambda: elapsed[0]), \
                        patch("robinhood_review.market.sleep", side_effect=advance):
                    if expired == "lease":
                        with self.assertRaises(LostLease):
                            earnings_options_context(feed, rows(), now=NOW, deadline=160, check=check)
                    else:
                        result = earnings_options_context(feed, rows(), now=NOW, deadline=160, check=check)["XYZ"]
                        self.assertEqual(result["reason"], "option_research_deadline")
                self.assertEqual([tool for tool, _ in feed.calls], ["get_equity_quotes"])
