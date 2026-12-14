"""Isolated fixture-provider lifecycle checks. These do not establish live forecast skill."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from robinhood_review.codex_mcp import READ_TOOLS
from robinhood_review.decision_policy import VERSION as JUDGMENT_VERSION
from robinhood_review.job_workflows import FORECAST_CONTRACT, run_workflow
from robinhood_review.jobs import JobQueue, LostLease
from robinhood_review.market_sessions import regular_close
from robinhood_review.paper import PaperBook
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_discovery import Roster
from robinhood_review.paper_mcp import GuardedBook
from robinhood_review.paper_policy import BROAD_POLICY
from robinhood_review.practice import monitor
from robinhood_review.research import list_research


class FixtureProvider:
    """Return synthetic official-shaped public data, rejecting every unhandled tool."""

    timeout = 1

    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        days, day = [], clock().date()
        while len(days) < 84:
            day -= timedelta(days=1)
            if regular_close(day):
                days.append(day)
        self.days = sorted(days)
        self.prices = {day: Decimal(100) + Decimal(index) * Decimal(".7") + (3 if index % 6 >= 3 else 0)
                       for index, day in enumerate(self.days)}
        self.mid = self.prices[self.days[-1]]
        self.bid_size = self.ask_size = 100
        self.quote_delay = timedelta(0)
        self.earnings_mode = False
        self.missing_reference = False
        self.option_id = "12345678-1111-2222-3333-123456789abc"
        self.chain_id = "12345678-aaaa-bbbb-cccc-123456789abc"

    def enable_earnings(self):
        self.earnings_mode = True
        self.reports = []
        for index, reaction in zip((8, 20, 32, 44), ("-.02", ".10", ".12", ".14")):
            before, after = self.days[index:index + 2]
            self.prices[after] = self.prices[before] * (1 + Decimal(reaction))
            self.reports.append({"report": {"date": before.isoformat(), "timing": "pm", "verified": True},
                                 "eps": {"actual": "1.0", "estimate": ".9"}})
        self.current_report = {"symbol": "FIX", "report": {"date": self.clock().date().isoformat(),
                                                             "timing": "pm", "verified": True},
                               "eps": {"actual": None, "estimate": "1.0"}}

    def option_contract(self):
        return {"id": self.option_id, "chain_id": self.chain_id, "chain_symbol": "FIX", "type": "call",
                "strike_price": str(self.mid), "expiration_date": "2026-12-11", "underlying_type": "equity",
                "trade_value_multiplier": "100.0000", "state": "active", "tradability": "tradable",
                "sellout_datetime": "2026-12-11T15:30:00-05:00"}

    def call(self, tool, args):
        if tool not in READ_TOOLS:
            raise AssertionError(f"Fixture forbids brokerage action {tool}")
        self.calls.append((tool, deepcopy(args)))
        now = self.clock()
        if tool == "get_accounts":
            return {"accounts": [{"account_number": "fixture-only-0000", "state": "active", "is_default": True,
                                   "brokerage_account_type": "individual", "agentic_allowed": False}]}
        if tool == "get_equity_positions":
            return {"positions": [], "next": None}
        if tool == "get_earnings_calendar":
            return {"results": [self.current_report] if self.earnings_mode else []}
        if tool == "get_earnings_results":
            if self.earnings_mode:
                return {"results": [self.current_report, *self.reports]}
            return {"results": [{"report": {"date": self.days[0].isoformat(), "timing": "pm", "verified": True},
                                  "eps": {"actual": "1.0"}}]}
        if tool in {"get_financials", "get_equity_analyst_ratings"}:
            return {"results": []}
        if tool == "get_equity_fundamentals":
            return {"results": [{"symbol": ticker, "market_date": now.date().isoformat(), "pe_ratio": "22",
                                   "market_cap": "50000000000", "sector": "Industrials"} for ticker in args["symbols"]]}
        if tool == "get_equity_historicals":
            return {"results": [{"symbol": ticker, "bars": [
                {"begins_at": f"{day}T00:00:00Z", "session": "reg", "interpolated": False,
                 "open_price": str(price), "high_price": str(price + 1), "low_price": str(price - 1),
                 "close_price": str(price), "volume": 300000}
                for day, price in self.prices.items()]} for ticker in args["symbols"]]}
        if tool == "get_equity_quotes":
            stamp = now.isoformat()
            return {"results": [{"quote": {"symbol": ticker, "state": "active", "has_traded": True,
                                             "bid_price": str(self.mid - Decimal(".01")),
                                             "ask_price": str(self.mid + Decimal(".01")),
                                             "venue_bid_time": stamp, "venue_ask_time": stamp},
                                   "close": {"symbol": ticker, "date": self.days[-1].isoformat(),
                                             "price": str(self.prices[self.days[-1]]), "interpolated": False,
                                             "source": "fixture-settled-close"}} for ticker in args["symbols"]
                                if not self.missing_reference or ticker != "FIX"]}
        if tool == "get_equity_price_book":
            return {"books": [{"symbol": ticker, "updated_at": (now - self.quote_delay).isoformat(),
                                "bids": [{"price": str(self.mid - Decimal(".01")), "quantity": self.bid_size}],
                                "asks": [{"price": str(self.mid + Decimal(".01")), "quantity": self.ask_size}]}
                               for ticker in args["symbols"]]}
        if tool == "get_option_chains":
            return {"chains": [{"id": self.chain_id, "symbol": "FIX", "can_open_position": True,
                                 "settle_on_open": False, "trade_value_multiplier": "100.0000", "cash_component": None,
                                 "underlying_instruments": [{"symbol": "FIX"}], "expiration_dates": ["2026-12-11"]}]}
        if tool == "get_option_instruments":
            return {"instruments": [self.option_contract()]}
        if tool == "get_option_quotes":
            return {"results": [{"quote": {"instrument_id": self.option_id, "bid_price": "3.45", "ask_price": "3.50",
                                             "bid_size": 40, "ask_size": 40, "implied_volatility": ".6",
                                             "updated_at": now.isoformat()}}]}
        raise AssertionError(f"Unhandled fixture tool {tool}")


def fixture_brief(now):
    return {"ticker": "FIX", "kind": "thesis", "event_id": "setup", "event_date": now.date().isoformat(),
            "title": "Fixture industrial demand setup", "summary": "Synthetic demand evidence with margin uncertainty.",
            "evidence": ["Fixture issuer evidence predates this judgment."], "risks": ["Demand could reverse."],
            "watch_next": ["Check fixture order growth."], "invalidation": "Orders decline.",
            "decision_context": {"company_name": "Fixture Industrial", "business": "Fixture machine sales.",
                                 "expectations": "Fixture consensus expects growth.", "upside": "Orders accelerate.",
                                 "downside": "Margins weaken.", "takeaway": "A partial paper allocation fits uncertainty."},
            "sources": [{"label": "Fixture issuer", "url": "https://issuer.example/fixture", "role": "primary",
                         "finding": "Synthetic issuer order growth."},
                        {"label": "Fixture independent analysis", "url": "https://publisher.example/fixture",
                         "role": "independent", "finding": "Synthetic margin counterevidence.", "stance": "mixed"}]}


class PaperEndToEndTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="paper-e2e-fixture-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime.fromisoformat("2026-12-01T10:30:05-05:00")
        self.clock = lambda: self.now
        self.feed = FixtureProvider(self.clock)
        self.queue = JobQueue(self.root / "automation.sqlite3", clock=self.clock)
        self.queue.initialize()
        self.book = PaperBook(self.root / "paper.sqlite3", clock=self.clock)
        self.book.configure("30000")
        self.analysis_calls = 0
        self.proposals = None
        self.stack = self.enterContext(ExitStack())
        self.stack.enter_context(patch.dict("os.environ", {"PORTFOLIO_DESK_REVIEWED_ENTRY_POLICY": BROAD_POLICY,
                                                          "PORTFOLIO_DESK_EXTENDED": "1"}))
        self.stack.enter_context(patch("robinhood_review.paper_pipeline.load_roster",
                                      return_value=Roster(("FIX",), {"origin": "isolated_fixture"})))
        self.stack.enter_context(patch("robinhood_review.job_workflows.GuardedBook", side_effect=self.guarded_book))
        self.stack.enter_context(patch("robinhood_review.paper_pipeline.DecisionJournal", side_effect=self.journal))
        for module in ("job_workflows", "market", "paper_pipeline", "practice"):
            frozen = self.stack.enter_context(patch(f"robinhood_review.{module}.datetime", wraps=datetime))
            frozen.now.side_effect = lambda zone: self.now.astimezone(zone)

    def guarded_book(self, path, check):
        book = GuardedBook(path, check)
        book.clock = self.clock
        return book

    def journal(self, path, *, check):
        return DecisionJournal(path, check=check, clock=self.clock)

    @contextmanager
    def connect(self, *_):
        yield self.feed

    def decision(self, **changes):
        return {"ticker": "FIX", "strategy": "shares", "reason": "setup_supported",
                "rationale": "Fixture trend and sourced orders support a partial position.",
                "thesis": "Fixture order growth persists.", "alternative": "Stay in virtual cash.",
                "invalidation": "Fixture orders decline.", "direction": "up", "expected_underlying_pct": 3,
                "confidence": .6, "probability_up": .6,
                "expected_return_range_pct": {"low": -4, "high": 8, "coverage": .8},
                "probability_basis": "Uncalibrated fixture judgment.", "uncertainty": "Synthetic sparse evidence.",
                "evidence_basis": ["Fixture primary growth and independent margin warning."],
                "allocation": {"cash_pct": 10, "rationale": "Partial exposure matches fixture uncertainty.",
                               "downside": "Fixture order weakness could cause a loss."},
                "trade_assessment": {"decisive_factor": "supported_setup",
                                     "net_edge_rationale": "Positive fixture scenarios cover observed spread and slippage.",
                                     "downside_and_mitigation": "Order reversal could gap through the stop. Limit virtual size.",
                                     "smaller_position_vs_cash": "A ten-percent paper cash allocation limits the downside.",
                                     "reconsider_when": "Reassess weaker order evidence or quote deterioration."}, **changes}

    def analyze(self, kind, symbols, context):
        self.analysis_calls += 1
        self.assertEqual((kind, symbols), ("paper", ["FIX"]))
        self.assertIn("investment_evidence", context["ranking_inputs"][0])
        return self.proposals or {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                                  "summary": "Isolated synthetic qualifying setup.",
                                  "briefs": [fixture_brief(self.now)], "decisions": [self.decision()]}

    def start_job(self):
        with self.queue._write() as db:
            self.queue._enqueue(db, "paper", self.now.replace(second=0, microsecond=0))
        return self.queue.running(self.queue.claim({"paper"}))

    def workflow(self, job):
        return run_workflow(self.queue, job, self.root, connect=self.connect, analyze=self.analyze)

    def enter_position(self):
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "filled", output)
        self.queue.complete(job, output)
        position, = self.book.summary()["open_positions"]
        return job, output, position

    def monitor(self):
        return monitor(self.book, mcp_factory=lambda: self.connect(), positions_only=True)

    def test_discovery_allocation_fill_and_persistent_recovery(self):
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "filled", output)
        original, = self.book.summary()["open_positions"]
        self.assertGreater(Decimal(original["entry_cost"]), 500)
        self.assertLessEqual(Decimal(original["entry_cost"]), 3000)
        prediction = self.book.get_prediction(original["prediction_id"])
        self.assertEqual(prediction["evidence"]["judgment_version"], JUDGMENT_VERSION)
        self.assertEqual(prediction["evidence"]["trade_assessment"], self.decision()["trade_assessment"])
        self.assertEqual(self.analysis_calls, 1)
        self.queue.fail(job, "Fixture crash after committed fill", retry=True)
        self.now += timedelta(seconds=15)
        self.queue = JobQueue(self.queue.path, clock=self.clock)
        self.queue.initialize()
        resumed = self.queue.running(self.queue.claim({"paper"}))
        recovered = self.workflow(resumed)
        self.assertEqual(recovered["decision"], "existing_fill")
        self.assertEqual(recovered["fill_id"], output["fill_id"])
        self.assertEqual(self.analysis_calls, 1)
        self.assertEqual(len(self.book.summary()["open_positions"]), 1)
        self.queue.complete(resumed, recovered)
        records = DecisionJournal(self.root / "paper-decisions.sqlite3", clock=self.clock).for_job(job["id"])
        self.assertTrue(any(row["stage"] == "quantitative_screen" for row in records))
        self.assertTrue(any(row["stage"] == "quantitative_evidence" for row in records))
        self.assertTrue(any(row["stage"] == "execution" and row["disposition"] == "accepted" for row in records))
        self.assertEqual(len(list_research(path=self.root / "research.sqlite3")), 1)

    def exercise_exit(self, reason):
        _, _, position = self.enter_position()
        entry_cost = Decimal(position["entry_cost"])
        prediction = self.book.get_prediction(position["prediction_id"])
        self.now += timedelta(minutes=5)
        if reason == "time":
            self.now = datetime.fromisoformat(prediction["exit_after"]) + timedelta(seconds=5)
        else:
            self.feed.mid *= Decimal(".90") if reason == "stop_loss" else Decimal("1.15")
        self.feed.quote_delay = timedelta(minutes=3)
        stale = self.monitor()
        self.assertEqual(stale["closed"], [])
        self.assertEqual(len(self.book.summary()["open_positions"]), 1)
        self.feed.quote_delay = timedelta(0)
        closed = self.monitor()
        self.assertEqual(closed["closed"], [position["id"]])
        saved = self.book.get_position(position["id"])
        self.assertEqual(saved["exit_execution"]["reason"], reason)
        exit_value = Decimal(saved["exit_execution"]["gross"]) - Decimal(saved["exit_execution"]["fee"])
        summary = self.book.summary()
        self.assertEqual(Decimal(summary["cash"]), (Decimal(30000) - entry_cost + exit_value).quantize(Decimal(".01")))
        self.assertEqual(Decimal(summary["realized_pnl"]), (exit_value - entry_cost).quantize(Decimal(".01")))
        self.assertEqual(self.monitor()["closed"], [])

    def test_stop_exit_uses_fresh_quote_and_updates_cash_once(self):
        self.exercise_exit("stop_loss")

    def test_profit_target_uses_fresh_quote_and_updates_cash_once(self):
        self.exercise_exit("take_profit")

    def test_time_exit_uses_fresh_quote_and_updates_cash_once(self):
        self.exercise_exit("time")

    def test_single_source_and_duplicate_proposals_do_not_create_extra_positions(self):
        brief = fixture_brief(self.now)
        brief["sources"] = brief["sources"][:1]
        self.proposals = {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                          "summary": "Fixture evidence does not qualify.",
                          "briefs": [brief], "decisions": [self.decision(), self.decision()]}
        job = self.start_job()
        output = self.workflow(job)
        self.assertNotEqual(output["decision"], "filled")
        self.assertEqual(self.book.summary()["open_positions"], [])
        self.assertEqual(output["brief_validation_counts"], {"missing_independent_source": 1})
        self.assertEqual(output["brief_ids"], [])

    def test_lost_lease_cannot_write_entry(self):
        job = self.start_job()
        self.queue.fail(job, "Fixture lease loss", retry=False)
        with self.assertRaises(LostLease):
            self.workflow(job)
        self.assertEqual(self.book.summary()["open_positions"], [])

    def test_stale_entry_quote_cannot_become_a_fill(self):
        self.feed.quote_delay = timedelta(minutes=3)
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "market_data_unavailable")
        self.assertEqual(self.book.summary()["open_positions"], [])
        self.assertEqual(output["entry"]["reasons"], ["Quote is stale."])

    def test_invalid_allocation_is_a_recorded_rejection(self):
        self.proposals = {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                          "summary": "Fixture invalid zero allocation.",
                          "briefs": [fixture_brief(self.now)],
                          "decisions": [self.decision(allocation={"cash_pct": 0, "rationale": "Invalid fixture zero.",
                                                                 "downside": "A loss is possible."})]}
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "blocked")
        self.assertEqual(output["entry"]["reason_code"], "invalid_cash_fraction")
        self.assertEqual(self.book.summary()["open_positions"], [])

    def test_new_judgment_contract_rejects_an_incomplete_assessment(self):
        self.proposals = {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                          "summary": "Fixture incomplete trade justification.", "briefs": [fixture_brief(self.now)],
                          "decisions": [self.decision(trade_assessment={"decisive_factor": "Only one required field."})]}
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "research_unavailable")
        self.assertEqual(output["assessment_coverage"]["contract_failures"], 1)
        self.assertEqual(self.book.summary()["open_positions"], [])
        record, = DecisionJournal(self.root / "paper-decisions.sqlite3", clock=self.clock).for_job(job["id"], stage="analyst")
        self.assertEqual(record["reasons"][0]["code"], "trade_assessment_incomplete")

    def test_missing_live_reference_defers_research_before_any_model_call(self):
        self.feed.missing_reference = True
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "research_unavailable")
        self.assertEqual(self.analysis_calls, 0)
        self.assertEqual(self.book.summary()["predictions"], [])
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 0)
        record, = DecisionJournal(self.root / "paper-decisions.sqlite3", clock=self.clock).for_job(job["id"], stage="analyst")
        self.assertEqual(record["reasons"][0]["code"], "forecast_reference_unavailable")
        self.assertFalse(record["evidence"]["model_called"])
        self.assertIsNone(record["forecast"])

    def test_positive_model_proposal_cannot_override_negative_net_scenarios(self):
        self.feed.prices = {day: Decimal(100) - Decimal(index) * Decimal(".3") + (3 if index % 6 >= 3 else 0)
                            for index, day in enumerate(self.feed.days)}
        self.feed.mid = self.feed.prices[self.feed.days[-1]]
        job = self.start_job()
        output = self.workflow(job)
        self.assertEqual(output["decision"], "blocked")
        details = output["entry"]["validation_details"]
        self.assertIn("nonpositive_expected_return", {row["code"] for row in details})
        self.assertEqual(self.book.summary()["open_positions"], [])

    def test_allocation_is_clipped_to_observed_executable_depth(self):
        self.feed.bid_size = self.feed.ask_size = 2
        _, _, position = self.enter_position()
        self.assertEqual(position["quantity"], "2")
        prediction = self.book.get_prediction(position["prediction_id"])
        self.assertEqual(prediction["evidence"]["sizing"]["quantity"], 2)

    def test_valid_duplicate_proposal_cannot_create_another_fill(self):
        self.proposals = {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                          "summary": "Fixture duplicate proposal.",
                          "briefs": [fixture_brief(self.now)], "decisions": [self.decision(), self.decision()]}
        job, _, _ = self.enter_position()
        records = DecisionJournal(self.root / "paper-decisions.sqlite3", clock=self.clock).for_job(job["id"])
        duplicates = [row for row in records if row["stage"] == "analyst_response"]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(duplicates[0]["reasons"][0]["code"], "unexpected_or_duplicate_proposal")
        self.assertEqual(len(self.book.summary()["open_positions"]), 1)

    def test_earnings_option_commits_contract_fees_and_round_trip_cash(self):
        self.feed.enable_earnings()
        brief = {**fixture_brief(self.now), "kind": "earnings", "event_id": "preview"}
        self.proposals = {"forecast_contract": FORECAST_CONTRACT, "judgment_version": JUDGMENT_VERSION,
                          "summary": "Fixture earnings option thesis.",
                          "briefs": [brief], "decisions": [self.decision(strategy="call")]}
        _, output, position = self.enter_position()
        execution = position["entry_execution"]
        qty = Decimal(execution["quantity"])
        self.assertGreater(Decimal(position["entry_cost"]), 500)
        self.assertEqual(Decimal(execution["fee"]), qty * Decimal(".65"))
        self.now += timedelta(minutes=5)
        closed = self.monitor()
        self.assertEqual(closed["closed"], [])
        prediction = self.book.get_prediction(position["prediction_id"])
        self.now = datetime.fromisoformat(prediction["exit_after"]) + timedelta(seconds=5)
        closed = self.monitor()
        self.assertEqual(closed["closed"], [position["id"]])
        saved = self.book.get_position(position["id"])
        exit_execution = saved["exit_execution"]
        self.assertEqual(Decimal(exit_execution["fee"]), qty * Decimal(".65"))
        expected = Decimal(30000) - Decimal(position["entry_cost"]) + Decimal(exit_execution["gross"]) - Decimal(exit_execution["fee"])
        self.assertEqual(Decimal(self.book.summary()["cash"]), expected.quantize(Decimal(".01")))


if __name__ == "__main__":
    unittest.main()
