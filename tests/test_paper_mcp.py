import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import nullcontext
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from robinhood_review.paper import PaperBook
from robinhood_review.paper_mcp import GuardedBook, LeaseStopped, PaperTools, dispatch, serve
from robinhood_review.schedule import Schedule


class PaperMcpTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.now = datetime.fromisoformat("2026-11-13T10:25:00-05:00")
        self.client = Mock()
        self.broker = Mock(side_effect=lambda: nullcontext(self.client))
        self.tools = PaperTools(self.directory, self.broker)
        self.guard = Schedule(self.tools.guard_path, clock=lambda: self.now)
        self.ledger = PaperBook(self.tools.ledger, clock=lambda: self.now)
        self.ledger.configure("30000")

    def start_lease(self):
        self.guard.arm("paper")
        self.now += timedelta(minutes=5)
        result = self.guard.claim("paper")
        self.assertEqual(result["decision"], "run")
        clock = Mock(wraps=datetime)
        clock.now.side_effect = lambda zone=None: self.now.astimezone(zone)
        patches = [
            patch("robinhood_review.paper_mcp.Schedule", return_value=self.guard),
            patch("robinhood_review.paper_mcp.GuardedBook", side_effect=self.guarded_book),
            patch("robinhood_review.practice.datetime", clock),
            patch("robinhood_review.practice.stock_analysis", return_value={"technicals": {
                "last_bar_at": (self.now - timedelta(days=1)).isoformat(),
                "signals": {"rsi_vs_50": "bullish", "close_vs_sma20": "bullish"},
            }}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return result["token"]

    def guarded_book(self, path, check):
        book = GuardedBook(path, check)
        book.clock = lambda: self.now
        return book

    def entry(self, token, *, budget=500):
        prediction = self.ledger.predict({
            "symbol": "XYZ", "strategy": "fixture", "direction": "up", "horizon_days": 1,
            "thesis": "Synthetic test only.", "exit_plan": "Exit one hour after the fixture starts.",
            "instrument": {"kind": "stock", "symbol": "XYZ"}, "max_loss_usd": str(budget),
            "evidence": {"fixture": True, "as_of": self.now.isoformat()},
            "exit_after": (self.now + timedelta(hours=1)).isoformat(),
        })
        return {"lease_token": token, "prediction_id": prediction["id"], "candidate": {
            "quantity": 1, "fee_per_unit": "0.02", "slippage_bps": 5,
            "max_loss": budget, "max_concentration_pct": 2, "scenario_source": "Synthetic fixture",
            "scenarios": [{"move_pct": -4, "weight": .25}, {"move_pct": 4, "weight": .75}],
        }}

    def quote(self, tool, args, *, age=15):
        symbol = args["symbols"][0]
        timestamp = (self.now - timedelta(seconds=age)).isoformat()
        if tool == "get_equity_price_book":
            return {"books": [{"symbol": symbol, "updated_at": timestamp,
                               "bids": [{"price": "99.90", "quantity": "20"}],
                               "asks": [{"price": "100.10", "quantity": "20"}]}]}
        self.assertEqual(tool, "get_equity_quotes")
        return {"results": [{"quote": {"symbol": symbol, "state": "active", "venue_bid_time": timestamp,
                                       "venue_ask_time": timestamp, "bid_price": "99.90", "ask_price": "100.10"}}]}

    def test_wire_tools_and_connection_without_write(self):
        self.client.call.side_effect = self.quote
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "paper_health"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_accounts"}},
        ]
        source = BytesIO(b"".join(json.dumps(msg).encode() + b"\n" for msg in messages))
        output = BytesIO()
        original = self.tools.ledger.read_bytes()
        serve(self.tools, source, output)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({tool["name"] for tool in replies[1]["result"]["tools"]},
                         {"paper_health", "paper_monitor", "paper_enter"})
        self.assertTrue(replies[2]["result"]["structuredContent"]["official_quote_connection"])
        self.assertEqual(replies[3]["error"]["code"], -32602)
        self.client.call.assert_called_once_with("get_equity_quotes", {"symbols": ["SPY"]})
        self.assertEqual(self.tools.ledger.read_bytes(), original)

    def test_invalid_lease_and_model_supplied_quote_fail_before_broker(self):
        with self.assertRaises(LeaseStopped):
            self.tools.call("paper_monitor", {"lease_token": "lease-" + "x" * 32})
        args = self.entry(self.start_lease())
        args["candidate"]["equity_quote"] = {"bid": "100", "ask": "101"}
        with self.assertRaisesRegex(ValueError, "Quotes come from Robinhood"):
            self.tools.call("paper_enter", args)
        self.broker.assert_not_called()
        self.assertFalse(self.tools.lock_path.exists())

    def test_guarded_entry_uses_official_depth_and_rejects_stale_input(self):
        args = self.entry(self.start_lease())
        self.client.call.side_effect = lambda *request: self.quote(*request, age=360)
        self.assertIsNone(self.tools.call("paper_enter", args)["fill"])
        self.assertEqual(self.ledger.summary()["buying_power"], "30000.00")
        self.client.call.side_effect = self.quote
        result = self.tools.call("paper_enter", args)
        self.assertTrue(result["validation"]["can_paper_trade"])
        self.assertEqual(result["fill"]["quote"]["source"], "Robinhood displayed equity order book")
        self.assertEqual(len(self.ledger.summary()["open_positions"]), 1)

    def test_optional_concentration_mandate_and_warning_only_entry(self):
        args = self.entry(self.start_lease(), budget=3000)
        self.client.call.side_effect = self.quote
        args["candidate"]["quantity"] = 20
        rejected = self.tools.call("paper_enter", args)
        self.assertIsNone(rejected["fill"])
        self.assertIn("symbol_concentration", [r["code"] for r in rejected["validation"]["reason_details"]])
        del args["candidate"]["max_concentration_pct"]
        filled = self.tools.call("paper_enter", args)["fill"]
        self.assertTrue(filled["symbol_concentration_warning"])
        self.assertGreater(float(filled["entry_cost"]), 2000)

    def test_disarm_during_monitor_prevents_ledger_write(self):
        token = self.start_lease()

        def revoke(*request):
            self.guard.disarm("paper")
            return self.quote(*request)

        self.client.call.side_effect = revoke
        original = self.tools.ledger.read_bytes()
        response = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "paper_monitor", "arguments": {"lease_token": token},
        }}, self.tools)
        self.assertTrue(response["result"]["isError"])
        self.assertNotIn(token, repr(response))
        self.assertEqual(self.tools.ledger.read_bytes(), original)

    def test_parallel_servers_use_one_sqlite_lock(self):
        first_acquired, release_first, second_attempting = Event(), Event(), Event()

        def first():
            with self.tools._lock():
                first_acquired.set()
                release_first.wait(5)

        def second():
            second_attempting.set()
            with PaperTools(self.directory, self.broker)._lock():
                return True

        with ThreadPoolExecutor(2) as pool:
            future_first = pool.submit(first)
            try:
                self.assertTrue(first_acquired.wait(5))
                future_second = pool.submit(second)
                self.assertTrue(second_attempting.wait(5))
                with self.assertRaises(TimeoutError):
                    future_second.result(timeout=.05)
            finally:
                release_first.set()
            future_first.result(timeout=5)
            self.assertTrue(future_second.result(timeout=5))
