import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from robinhood_review import practice
from robinhood_review.market import ExtendedQuoteError, observed_quote
from robinhood_review.paper import PaperBook


STOCK = {"kind": "stock", "symbol": "XYZ"}
OPTION = {"kind": "option", "symbol": "XYZ", "option_type": "call", "strike": "100",
          "expiration": "2026-11-27", "contract_id": "contract"}


class ExtendedExecutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = datetime.fromisoformat("2026-11-18T16:10:00-05:00")
        self.book = PaperBook(Path(temporary.name) / "paper.sqlite3", clock=lambda: self.now)
        self.book.configure("30000")
        self.client = Mock()
        self.client.call.side_effect = self.market
        self.bid = "99.90"
        self.ask = "100.10"
        self.quote_changes = {}
        self.book_changes = {}

    def market(self, tool, args):
        self.assertIn(tool, ("get_equity_quotes", "get_equity_price_book"))
        symbol = args["symbols"][0]
        stamp = (self.now - timedelta(seconds=5)).isoformat()
        bid, ask = (self.bid, self.ask) if symbol == "XYZ" else ("500.00", "500.10")
        if tool == "get_equity_price_book":
            return {"books": [{"symbol": symbol, "updated_at": stamp,
                               "bids": [{"price": bid, "quantity": 20}],
                               "asks": [{"price": ask, "quantity": 20}], **self.book_changes}]}
        return {"results": [{"quote": {"symbol": symbol, "state": "active", "has_traded": True,
                                       "venue_bid_time": stamp, "venue_ask_time": stamp,
                                       "venue_last_non_reg_trade_time": stamp, "last_non_reg_trade_price": ask,
                                       "bid_price": bid, "ask_price": ask, **self.quote_changes}}]}

    def quote(self, *, depth=True, instrument=STOCK):
        return observed_quote(self.client, instrument, depth=depth, allow_extended=True, now=self.now)

    def prediction(self, instrument=STOCK, **extra):
        return self.book.predict({
            "symbol": "XYZ", "strategy": "fixture", "direction": "up", "horizon_days": 1,
            "thesis": "Measure the response to new information.",
            "exit_plan": "Use the preregistered time and downside thresholds.",
            "instrument": instrument, "max_loss_usd": "500",
            "evidence": {"as_of": self.now.isoformat(), "fixture": True},
            "exit_after": (self.now + timedelta(hours=1)).isoformat(), "stop_loss_pct": "5", **extra,
        })

    def patch_clocks(self):
        for module in ("market", "practice"):
            clock = Mock(wraps=datetime)
            clock.now.side_effect = lambda zone=None: self.now.astimezone(zone)
            patcher = patch(f"robinhood_review.{module}.datetime", clock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def candidate(self, prediction):
        return {"prediction_id": prediction["id"], "candidate": {
            "quantity": 1, "fee_per_unit": "0.02", "slippage_bps": 0,
            "max_loss": 500, "max_concentration_pct": 2, "scenario_source": "Synthetic fixture",
            "scenarios": [{"move_pct": -4, "weight": .25}, {"move_pct": 4, "weight": .75}],
        }}

    def test_virtual_entry_and_stop_use_observed_touches_and_net_costs(self):
        self.patch_clocks()
        prediction = self.prediction()
        with self.assertRaisesRegex(ValueError, "explicit paper authorization"):
            self.book.open(prediction["id"], self.quote(), 1)
        result = practice.enter(self.book, self.candidate(prediction), allow_extended=True,
                                mcp_factory=lambda: nullcontext(self.client), require_benchmark=True,
                                analysis={"technicals": {"last_bar_at": (self.now - timedelta(days=1)).isoformat(),
                                                         "signals": {"rsi_vs_50": "bullish", "close_vs_sma20": "bullish"}}})
        self.assertTrue(result["validation"]["can_paper_trade"], result)
        opened = result["fill"]
        self.assertEqual(opened["price"], "100.10")
        self.assertEqual(opened["slippage_bps"], "15")
        self.assertEqual(opened["slippage_cost"], "0.150150")
        self.assertEqual(opened["execution_style"], "extended_marketable_limit")
        self.assertEqual(opened["quote"]["extended_market"]["session"], "after_hours")
        self.assertEqual(self.book.summary()["cash"], "29899.73")
        self.now += timedelta(minutes=3)
        self.bid, self.ask = "89.90", "90.10"
        with self.assertRaises(ExtendedQuoteError) as raised:
            self.book.close(opened["id"], self.quote(), allow_extended=True, reason="manual")
        self.assertEqual(raised.exception.detail["code"], "extended_exit_signal")
        report = practice.monitor(self.book, mcp_factory=lambda: nullcontext(self.client),
                                  allow_extended=True, positions_only=True)
        self.assertEqual(report["closed"], [opened["id"]])
        state = self.book.summary()
        self.assertEqual(state["cash"], "29989.48")
        self.assertEqual(state["realized_pnl"], "-10.52")
        self.assertEqual(state["trade_history"][0]["exit_execution"]["price"], "89.90")
        self.assertEqual(state["trade_history"][0]["outcome"]["reason"], "stop_loss")

    def test_small_provider_skew_waits_for_real_clock_and_preserves_quote_times(self):
        self.patch_clocks()
        observed = self.now + timedelta(seconds=1.5)
        self.quote_changes = {"venue_bid_time": observed.isoformat(), "venue_ask_time": observed.isoformat()}
        def advance(seconds):
            self.now += timedelta(seconds=seconds)
        with patch("robinhood_review.market.sleep", side_effect=advance) as wait:
            quote = observed_quote(self.client, STOCK, allow_extended=True)
        wait.assert_called_once_with(1.5)
        self.assertEqual(datetime.fromisoformat(quote["as_of"]), observed)
        self.assertEqual(quote["extended_market"]["bid_as_of"], observed.isoformat())

    def test_large_future_skew_and_explicit_cutoff_never_wait_or_rewrite(self):
        self.patch_clocks()
        for seconds, fixed_cutoff in ((3, False), (1, True)):
            observed = self.now + timedelta(seconds=seconds)
            self.quote_changes = {"venue_bid_time": observed.isoformat(), "venue_ask_time": observed.isoformat()}
            with self.subTest(seconds=seconds), patch("robinhood_review.market.sleep") as wait:
                with self.assertRaises(ExtendedQuoteError):
                    observed_quote(self.client, STOCK, allow_extended=True, now=self.now if fixed_cutoff else None)
                wait.assert_not_called()

    def test_session_depth_and_distinct_timestamps_fail_closed(self):
        cases = [
            ({"venue_ask_time": (self.now - timedelta(seconds=31)).isoformat()}, {}, "extended_quote_stale"),
            ({"venue_last_non_reg_trade_time": (self.now - timedelta(seconds=61)).isoformat()}, {}, "extended_quote_stale"),
            ({"venue_bid_time": (self.now - timedelta(minutes=11)).isoformat()}, {}, "extended_quote_stale"),
            ({}, {"bids": []}, "extended_depth_missing"),
            ({}, {"asks": [{"price": "100.11", "quantity": 20}]}, "extended_depth_mismatch"),
            ({}, {"updated_at": (self.now - timedelta(seconds=31)).isoformat()}, "extended_quote_stale"),
        ]
        for self.quote_changes, self.book_changes, code in cases:
            with self.subTest(code=code), self.assertRaises(ExtendedQuoteError) as raised:
                self.quote()
            self.assertEqual(raised.exception.detail["code"], code)
        self.quote_changes = self.book_changes = {}
        self.bid, self.ask = "99.40", "100.60"
        with self.assertRaises(ExtendedQuoteError) as raised:
            self.quote()
        self.assertEqual(raised.exception.detail["code"], "extended_spread")
        self.assertEqual(self.quote(depth=False)["bid"], "99.40")

    def test_premarket_and_early_close_eligibility(self):
        for wall, session in (("2026-11-18T07:15:00-05:00", "pre_market"),
                              ("2026-11-27T13:15:00-05:00", "after_hours")):
            self.now = datetime.fromisoformat(wall)
            self.assertEqual(self.quote()["extended_market"]["session"], session)
        for wall in ("2026-11-18T06:30:00-05:00", "2026-11-18T20:15:00-05:00", "2026-11-27T17:15:00-05:00"):
            self.now = datetime.fromisoformat(wall)
            self.client.reset_mock()
            with self.assertRaises(ExtendedQuoteError) as raised:
                self.quote()
            self.assertEqual(raised.exception.detail["code"], "extended_window_unavailable")
            self.client.call.assert_not_called()
        self.now = datetime.fromisoformat("2026-11-18T20:15:00-05:00")
        self.assertEqual(self.quote(depth=False)["extended_market"]["session"], "overnight")

    def test_ledger_rechecks_depth_whole_shares_and_clock(self):
        prediction = self.prediction()
        quote = self.quote()
        for qty, code in (("1.5", "extended_fractional_quantity"), ("21", "extended_insufficient_depth")):
            with self.assertRaises(ExtendedQuoteError) as raised:
                self.book.open(prediction["id"], quote, qty, allow_extended=True)
            self.assertEqual(raised.exception.detail["code"], code)
        self.now += timedelta(seconds=26)
        with self.assertRaises(ExtendedQuoteError) as raised:
            self.book.open(prediction["id"], quote, 1, allow_extended=True)
        self.assertEqual(raised.exception.detail["code"], "extended_quote_stale")
        self.assertEqual(self.book.summary()["cash"], "30000.00")
        self.assertIsNone(self.book.entry_for(prediction["id"]))

    def test_missing_depth_can_mark_but_cannot_execute_even_at_stop(self):
        self.patch_clocks()
        opened = self.book.open(self.prediction()["id"], self.quote(), 1, allow_extended=True)
        self.now += timedelta(minutes=1)
        self.bid, self.ask = "89.90", "90.10"
        self.book_changes["bids"] = []
        report = practice.monitor(self.book, mcp_factory=lambda: nullcontext(self.client),
                                  allow_extended=True, positions_only=True)
        self.assertEqual(report["marked"], [opened["id"]])
        self.assertEqual(report["closed"], [])
        self.assertEqual(report["unavailable"][0]["reason_details"][0]["code"], "extended_depth_missing")
        self.assertEqual(self.book.get_position(opened["id"])["last_price"], "89.90")

    def test_observation_mode_marks_an_actionable_extended_stop_without_depth_or_fill(self):
        self.patch_clocks()
        opened = self.book.open(self.prediction()["id"], self.quote(), 1, allow_extended=True)
        self.now += timedelta(minutes=1)
        self.bid, self.ask = "89.90", "90.10"
        self.client.reset_mock()
        report = practice.monitor(self.book, mcp_factory=lambda: nullcontext(self.client), allow_extended=True,
                                  positions_only=True, execute_extended=False)
        self.assertEqual(report["marked"], [opened["id"]])
        self.assertEqual(report["closed"], [])
        self.assertEqual(report["unavailable"], [])
        self.assertTrue(all(request.args[0] == "get_equity_quotes" for request in self.client.call.call_args_list))
        self.assertEqual(self.book.get_position(opened["id"])["last_price"], "89.90")

    def test_options_do_not_fetch_extended_execution_quotes(self):
        self.patch_clocks()
        prediction = self.prediction(instrument=OPTION)
        with self.assertRaises(ExtendedQuoteError) as raised:
            self.quote(instrument=OPTION)
        self.assertEqual(raised.exception.detail["code"], "extended_instrument")
        result = practice.enter(self.book, self.candidate(prediction), allow_extended=True,
                                mcp_factory=lambda: nullcontext(self.client))
        self.assertIsNone(result["fill"])
        self.assertEqual(result["validation"]["reason_details"][0]["code"], "extended_instrument")
        self.client.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
