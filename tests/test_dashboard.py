from email.message import Message
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from robinhood_review.dashboard import DashboardData, DashboardHandler


class StubBroker:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def call(self, tool, arguments):
        if tool == "get_accounts":
            return {"accounts": [{
                "account_number": "demo-1234", "rhs_account_number": "sample-id",
                "state": "active", "brokerage_account_type": "individual", "is_default": True,
            }]}
        if tool == "get_portfolio":
            return {"total_value": "900", "currency": "USD", "cash": "900",
                    "buying_power": {"buying_power": "800"}}
        if tool == "get_equity_orders":
            return {"orders": [{"symbol": "TEST", "side": "buy", "type": "limit",
                                "trigger": "immediate", "quantity": "3", "cumulative_quantity": "1",
                                "price": "50"}] if arguments["state"] == "confirmed" else []}
        if tool == "get_equity_positions":
            return {"positions": []}
        if tool == "get_pnl_trade_history" and arguments.get("cursor") == "more":
            return {"trades": [{"symbol": "TWO", "realized_gain": "15.25"}]}
        if tool == "get_pnl_trade_history":
            return {"trades": [{"symbol": "ONE", "realized_gain": "-25.00", "account_number": "demo-1234"}], "next_cursor": "more"}
        raise AssertionError(f"Unexpected broker tool: {tool}")


class DashboardDataTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.data = DashboardData(
            history_path=root / "history.sqlite", journal_path=root / "journal.sqlite",
            trade_path=root / "trades.json", research_reader=lambda: [
                {"title": "Single source", "kind": "thesis", "sources": [
                    {"role": "primary", "url": "https://issuer.example", "finding": "Filing."}]},
                {"title": "Source comparison", "kind": "thesis", "sources": [
                    {"role": "primary", "url": "https://issuer.example", "finding": "Filing."},
                    {"role": "independent", "url": "https://publication.example", "finding": "Context."}]},
            ],
            mcp=StubBroker,
        )

    def test_refresh_saves_snapshot_and_trade_pages_without_full_identifiers(self):
        self.assertIsNone(self.data.read()["trades"])
        result = self.data.refresh()
        self.assertEqual(result["snapshots"][0]["account_last4"], "1234")
        self.assertEqual(result["trades"]["closing_trade_count"], 2)
        self.assertEqual(result["trades"]["net_pnl"], "-9.75")
        self.assertTrue(result["cash_detail"]["matches_gap"])
        self.assertEqual(result["cash_detail"]["open_buy_limits"][0]["amount"], "100.00")
        self.assertNotIn("demo-1234", repr(result))
        self.assertNotIn("sample-id", repr(result))
        self.assertEqual(len(self.data.refresh()["snapshots"]), 1)

    def test_record_and_review_share_the_journal_scorecard(self):
        result = self.data.record({
            "symbol": "sample", "action": "pass", "thesis": "Wait for guidance.",
            "invalidation": "Guidance changes.", "review_on": "2099-01-01", "risk_usd": "0",
        })
        decision = result["decisions"][0]
        self.assertEqual(decision["symbol"], "SAMPLE")
        self.assertEqual(decision["status"], "pending")
        self.assertEqual([brief["title"] for brief in result["research"]], ["Source comparison"])
        result = self.data.review({"id": decision["id"], "notes": "Stayed with the plan.", "process": "followed"})
        self.assertEqual(result["decisions"][0]["status"], "reviewed")
        cohort = next(iter(result["scorecard"]["monthly_cohorts"].values()))
        self.assertEqual(cohort["prospective_process_assessments"]["followed"], 1)


class DashboardOriginTests(unittest.TestCase):
    def authorization(self, *, host="127.0.0.1:8765", origin=None, write=False):
        handler = DashboardHandler.__new__(DashboardHandler)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8765))
        handler.headers = Message()
        handler.headers["Host"] = host
        if origin is not None:
            handler.headers["Origin"] = origin
        errors = []
        handler._json = lambda code, body: errors.append(code)
        return handler._authorized(write=write), errors

    def test_disallows_dns_rebinding_and_cross_origin_writes(self):
        self.assertEqual(self.authorization(host="other.example:8765"), (False, [HTTPStatus.FORBIDDEN]))
        self.assertEqual(self.authorization(origin="https://other.example", write=True), (False, [HTTPStatus.FORBIDDEN]))
        self.assertEqual(self.authorization(write=True), (False, [HTTPStatus.FORBIDDEN]))
        self.assertEqual(self.authorization(origin="http://127.0.0.1:8765", write=True), (True, []))
        self.assertEqual(self.authorization(), (True, []))
