import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from robinhood_review.job_workflows import _paper, _paper_entry, _submit_paper_prediction
from robinhood_review.market_sessions import in_regular_session
from robinhood_review.paper import PaperBook
from robinhood_review.paper_policy import choose_option, event_window
from robinhood_review.paper_sizing import SizingError, size_entry


class PaperPolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = datetime.fromisoformat("2026-11-16T10:30:00-05:00")
        self.book = PaperBook(Path(folder.name) / "paper.sqlite3", clock=lambda: self.now)
        self.book.configure("30000")
        self.report = {"date": "2026-11-16", "timing": "pm", "verified": True}
        self.brief = {"ticker": "XYZ", "event_date": self.report["date"], "key": "earnings:XYZ:preview",
                      "sources": [{"role": "primary", "url": "https://example.org/ir"},
                                  {"role": "independent", "url": "https://example.net/report"}],
                      "invalidation": "Demand misses the original forecast."}
        self.choice = {"ticker": "XYZ", "strategy": "shares", "direction": "up", "confidence": .65,
                       "allocation": {"cash_pct": 10, "rationale": "Moderate size given uncertain demand.",
                                      "downside": "The price can gap below the expected range."},
                       "expected_underlying_pct": 2, "thesis": "Fixture thesis.", "alternative": "Stay in cash."}
        self.inputs = {"window": event_window(self.report, self.now), "timing": "pm", "fundamentals": {"pe_ratio": "17"},
                       "metrics": {"technicals": {"last_bar_at": (self.now - timedelta(days=3)).isoformat(),
                                                  "signals": {"a": "bullish", "b": "bullish"}},
                                   "market_spy": {}, "earnings_history": {"events": [
                                       {"reaction_pct": move} for move in [-2, 3, 4, 5]]}}}
        self.job = "paper-20261116T153000Z"

    def test_event_bounds_and_exchange_holidays(self):
        self.assertEqual(self.inputs["window"]["exit_after"], "2026-11-17T15:30:00+00:00")
        with self.assertRaisesRegex(ValueError, "already"):
            event_window({**self.report, "timing": "am"}, self.now)
        with self.assertRaisesRegex(ValueError, "known AM or PM"):
            event_window({**self.report, "timing": None}, self.now)
        for stamp in ["2026-11-26T10:30:00-05:00", "2026-11-27T13:30:00-05:00"]:
            self.assertFalse(in_regular_session(datetime.fromisoformat(stamp)))
        self.assertTrue(in_regular_session(datetime.fromisoformat("2026-11-27T10:30:00-05:00")))

    def test_expensive_share_and_option_sizing_uses_cash_depth_and_costs(self):
        plan = self.choice["allocation"]
        quote = {"ask": "1200", "ask_size": 500, "bid_size": 30, "as_of": self.now.isoformat()}
        sized = size_entry(plan, "30000", quote, slippage_bps=Decimal(5))
        self.assertEqual(sized["quantity"], 2)
        option = {**quote, "ask": "10"}
        args = {"multiplier": 100, "fee": Decimal(".65"), "slippage_bps": Decimal(5)}
        self.assertEqual(size_entry(plan, "30000", option, **args)["quantity"], 2)
        self.assertEqual(size_entry(plan, "30000", {**option, "bid_size": 1}, **args)["quantity"], 1)
        for bad in (None, {**plan, "cash_pct": 101}, {**plan, "cash_pct": 0},
                    {**plan, "cash_pct": "NaN"}, {**plan, "downside": ""}):
            with self.subTest(plan=bad), self.assertRaises(SizingError):
                size_entry(bad, "30000", quote, slippage_bps=Decimal(5))
        with self.assertRaisesRegex(SizingError, "one whole unit"):
            size_entry({**plan, "cash_pct": 100}, "1001.79", option, **args)

    def test_ledger_rechecks_available_fraction_and_frozen_historical_terms(self):
        quote = {"instrument_id": "XYZ", "bid": "999", "ask": "1000", "as_of": self.now.isoformat(),
                 "bid_size": 100, "ask_size": 100, "source": "fixture"}
        plan = size_entry(self.choice["allocation"], "30000", quote, slippage_bps=Decimal(0))
        raw = {"symbol": "XYZ", "instrument": {"kind": "stock", "symbol": "XYZ"}, "strategy": "shares",
               "direction": "up", "thesis": "Fixture", "exit_plan": "Timed exit", "horizon_days": 1,
               "max_loss_usd": plan["budget_usd"], "evidence": {"sizing": plan}}
        p1, p2 = (self.book.predict(raw) for _ in range(2))
        self.book.open(p1["id"], quote, 3, practice_limits=True)
        with self.assertRaisesRegex(ValueError, "cash allocation"):
            self.book.open(p2["id"], quote, 3, practice_limits=True)
        legacy = self.book.predict({**raw, "evidence": {"execution": {"max_concentration_pct": "2"}}})
        with self.assertRaisesRegex(ValueError, "risk limits"):
            self.book.open(legacy["id"], quote, 1, practice_limits=True)
        self.assertEqual(self.book.summary()["cash"], "27000.00")

    def test_only_standard_contracts_before_verified_sellout(self):
        exit_at = datetime.fromisoformat("2026-11-17T10:30:00-05:00")
        base = {"chain_id": "regular", "chain_symbol": "XYZ", "expiration_date": "2026-11-20",
                "state": "active", "tradability": "tradable", "underlying_type": "equity",
                "type": "call", "trade_value_multiplier": "100.0000", "sellout_datetime": "2026-11-20T15:30:00-05:00"}
        valid = {**base, "id": "valid", "strike_price": "101"}
        equity_id = "b649c88a-7abb-4e77-97a6-e71a821849e0"

        class Feed:
            def call(inner, tool, args):
                if tool == "get_option_chains":
                    chain = {"symbol": "XYZ", "can_open_position": True, "trade_value_multiplier": "100.0000",
                             "underlying_instruments": [{"symbol": "", "instrument": f"https://example.test/instruments/{equity_id}/"}],
                             "expiration_dates": ["2026-11-20"]}
                    return {"chains": [{**chain, "id": "adjusted", "settle_on_open": True},
                                       {**chain, "id": "index", "settle_on_open": False, "underlying_instruments": []},
                                       {**chain, "id": "wrong-symbol", "settle_on_open": False,
                                        "underlying_instruments": [{"symbol": "OTHER", "instrument": "wrong-id"}]},
                                       {**chain, "id": "wrong-id", "settle_on_open": False,
                                        "underlying_instruments": [{"symbol": "", "instrument": "https://example.test/instruments/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/"}]},
                                       {**chain, "id": "regular", "settle_on_open": False}]}
                if tool == "search":
                    self.assertEqual(args["query"], "XYZ")
                    return {"results": [{"symbol": "XYZ", "instrument_id": equity_id}]}
                if "ids" in args:
                    self.assertEqual(args["ids"], "valid")
                    return {"instruments": [valid]}
                self.assertEqual(args["chain_id"], "regular")
                return {"instruments": [{**base, "id": "missing", "strike_price": "100", "sellout_datetime": None},
                                        {**base, "id": "adjusted", "strike_price": "100", "trade_value_multiplier": "50"},
                                        valid]}

        chosen = choose_option(Feed(), "XYZ", "call", Decimal("100"), exit_at)
        self.assertEqual(chosen["contract_id"], "valid")

    def test_scheduled_fill_retry_and_unavailable_depth_are_distinct(self):
        stamp = (self.now - timedelta(seconds=15)).isoformat()

        class Feed:
            def __init__(self):
                self.depth = True

            def call(inner, tool, args):
                if tool == "get_earnings_calendar":
                    return {"results": [{"symbol": "XYZ", "report": self.report}]}
                if tool == "get_equity_price_book":
                    return {"books": [{"symbol": "XYZ", "updated_at": stamp,
                                       "bids": [{"price": "99.90", "quantity": "20"}],
                                       "asks": [{"price": "100.10", "quantity": "20"}]}] if inner.depth else []}
                if tool == "get_equity_quotes":
                    return {"results": [{"quote": {"symbol": "SPY", "state": "active", "venue_bid_time": stamp,
                                                  "venue_ask_time": stamp, "bid_price": "599.90", "ask_price": "600.10"}}]}
                raise AssertionError(f"Unexpected broker tool {tool}")

        client = Feed()
        with patch("robinhood_review.practice.datetime", wraps=datetime) as practice, \
                patch("robinhood_review.job_workflows.datetime", wraps=datetime) as workflow, \
                patch("robinhood_review.market.datetime", wraps=datetime) as market:
            for clock in (practice, workflow, market):
                clock.now.side_effect = lambda zone=None: self.now.astimezone(zone)
            client.depth = False
            blocked = _paper_entry(self.book, self.job, self.choice, self.brief, self.inputs, client)
            self.assertEqual(blocked["status"], "market_data_unavailable")
            self.assertEqual(self.book.summary()["predictions"], [])
            client.depth = True
            opened = _paper_entry(self.book, self.job, self.choice, self.brief, self.inputs, client)
            self.assertEqual(opened["status"], "filled", opened)
            prediction = self.book.prediction_for_job(self.job)
            duplicate = _submit_paper_prediction(self.book, prediction, client)
            self.assertEqual(duplicate["fill_id"], opened["fill_id"])
            later = _paper_entry(self.book, "paper-20261116T183000Z", {**self.choice, "strategy": "put"},
                                 self.brief, self.inputs, client)
            self.assertEqual(later["status"], "existing_prediction")
            self.book.snapshot({"symbol": "SPY", "price": "600", "as_of": stamp, "source": "fixture"}, key=self.job)
            with patch("robinhood_review.job_workflows.GuardedBook", return_value=self.book):
                # Simulate an interruption after the ledger commit and before job completion.
                def unexpected_analysis(*_):
                    self.fail("A completed fill must be recovered before looking for a second opportunity.")

                outcome = _paper(None, {"id": self.job, "workflow": "paper"}, self.book.path.parent, client,
                                 unexpected_analysis)
                self.assertEqual(outcome["fill_id"], opened["fill_id"])
                self.assertEqual(outcome["decision"], "existing_fill")
        state = self.book.summary()
        self.assertEqual((len(state["predictions"]), len(state["open_positions"])), (1, 1))
        self.assertEqual(prediction["evidence"]["execution"]["quantity"], 20)
        self.assertEqual(prediction["max_loss_usd"], "3000.00")
        fill = self.book.entry_for(prediction["id"])
        self.assertGreater(Decimal(fill["entry_cost"]), 2000)
        self.assertEqual(fill["validation"]["warnings"][0]["code"], "symbol_concentration")
        self.assertFalse(fill["validation"]["warnings"][0]["would_block"])
        self.assertNotEqual(state["cash"], state["initial_cash"])


if __name__ == "__main__":
    unittest.main()
