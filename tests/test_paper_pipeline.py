import os
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from robinhood_review.job_workflows import FORECAST_CONTRACT, audit_briefs, run_workflow
from robinhood_review.paper import PaperBook
from robinhood_review.paper_decisions import DecisionJournal, assess_due
from robinhood_review.paper_pipeline import run_market_paper
from robinhood_review.paper_policy import BROAD_POLICY, EXTENDED_POLICY, INTRADAY_POLICY
from robinhood_review.jobs import LostLease
from robinhood_review.research import list_research


def proposal(symbol, kind, event, date):
    return {"ticker": symbol, "kind": kind, "event_id": event, "event_date": date,
            "title": f"{symbol} tested setup", "summary": "The company has stronger deliveries, with margin risk.",
            "evidence": ["Current dated financial report."], "risks": ["A demand reversal."],
            "watch_next": ["Check the next sector report."], "invalidation": "Materially weaker orders.",
            "decision_context": {key: "Contemporaneous, sourced assessment."
                                 for key in ("company_name", "business", "expectations", "upside", "downside", "takeaway")},
            "sources": [{"label": "Issuer", "url": "https://issuer.example/report", "role": "primary", "finding": "Issuer evidence."},
                        {"label": "Analyst", "url": "https://research.example/view", "role": "independent",
                         "finding": "Independent assessment of the evidence.", "stance": "mixed"}]}


class PaperPipelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime.fromisoformat("2026-11-17T10:30:05-05:00")
        self.queue = unittest.mock.Mock()
        self.clock = lambda: self.now
        self.path = self.root / "paper-decisions.sqlite3"

    def test_earnings_rejection_survives_saved_positive_proposal(self):
        job = {"workflow": "earnings", "id": "earnings-20261117T140000Z", "attempt": 1}
        data = {"summary": "Both earnings results qualify.", "briefs": [
            proposal("ABC", "earnings", "results", "2026-11-06"),
            proposal("DEF", "earnings", "results", "2026-11-16"),
        ]}

        @contextmanager
        def connect(*_):
            yield None

        def analyze(kind, symbols, context):
            self.assertEqual(kind, "earnings")
            self.assertEqual(set(symbols), {"ABC", "DEF"})
            self.assertEqual(context["event_date_ranges"]["earnings_results"]["earliest"], "2026-11-10")
            return data

        with patch("robinhood_review.job_workflows.get_snapshot",
                   return_value={"account_value": "1", "equities": {"positions": [
                       {"symbol": "ABC", "type": "stock"}, {"symbol": "DEF", "type": "stock"}]}}), \
                patch("robinhood_review.job_workflows.account_for", return_value={}), \
                patch("robinhood_review.job_workflows.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            output = run_workflow(self.queue, job, self.root, connect=connect, analyze=analyze)
        self.assertEqual(output["brief_ids"], [1])
        self.assertEqual(output["validation_counts"], {"event_out_of_window": 1, "accepted": 1})
        self.assertEqual([brief["ticker"] for brief in list_research(path=self.root / "research.sqlite3")], ["DEF"])
        records = DecisionJournal(self.path).for_job(job["id"], stage="brief_validation")
        by_ticker = {row["ticker"]: row for row in records}
        self.assertEqual(by_ticker["ABC"]["disposition"], "rejected")
        self.assertEqual(by_ticker["ABC"]["evidence"]["event_date"], "2026-11-06")
        self.assertEqual(by_ticker["DEF"]["disposition"], "accepted")
        self.assertNotIn("Both earnings", output["decision"])

    def test_results_are_saved_for_research_while_preview_still_requires_the_matching_calendar(self):
        journal = DecisionJournal(self.path, clock=self.clock)
        job = {"id": "paper-fixture", "workflow": "paper", "attempt": 1}
        results = proposal("XYZ", "earnings", "results", "2026-11-17")
        preview = proposal("ABC", "earnings", "preview", "2026-11-18")
        saved = []

        def persist(brief):
            saved.append(brief)
            return {"id": len(saved), **brief}

        rows, counts = audit_briefs(journal, job, {"briefs": [results, preview]}, ["XYZ", "ABC"], self.now.date(),
                                   policy=BROAD_POLICY, kind=None, save=persist, calendar_dates={})
        self.assertEqual([brief["ticker"] for _, brief in rows], ["XYZ"])
        self.assertEqual(counts, {"accepted": 1, "broker_calendar_mismatch": 1})
        by_symbol = {row["ticker"]: row for row in journal.for_job(job["id"], stage="brief_validation")}
        self.assertEqual(by_symbol["XYZ"]["disposition"], "accepted")
        self.assertEqual(by_symbol["ABC"]["disposition"], "rejected")

    def test_market_entry_and_pass_are_persisted_and_observed(self):
        self.exercise_market_entry()

    def test_comparison_archive_failure_does_not_block_guarded_paper_entry(self):
        self.exercise_market_entry(archive_error=ValueError("Comparison archive is unavailable."))

    def test_comparison_capture_cannot_continue_after_losing_the_production_lease(self):
        self.exercise_market_entry(archive_error=LostLease("Lease expired."))

    def test_intraday_event_uses_same_guarded_entry_and_distinct_policy(self):
        self.exercise_market_entry(triggered=True)

    def test_overnight_proposal_is_deferred_instead_of_filling(self):
        self.now = datetime.fromisoformat("2026-11-18T03:30:05-05:00")
        self.exercise_market_entry(triggered=True, overnight=True)

    def test_only_an_assessable_returned_ticker_clears_its_deferred_signal(self):
        self.exercise_market_entry(check_deferred=True)

    def exercise_market_entry(self, *, triggered=False, overnight=False, archive_error=None, check_deferred=False):
        job = ({"id": "paper-event-20261117T153005Z", "workflow": "paper_event", "attempt": 1} if triggered else
               {"id": "paper-20261117T153000Z", "workflow": "paper", "attempt": 1})
        trigger = ({"ticker": "ABC", "reason": "unusual_tape",
                    "observed_at": (self.now - timedelta(seconds=5)).isoformat(),
                    "evidence": {"return_pct": 2.5}} if triggered else None)
        book = PaperBook(self.root / "paper.sqlite3", clock=self.clock)
        book.configure("30000")
        technical = {"last_bar_at": "2026-11-16T16:00:00-05:00", "last_close": 100, "atr_14": 1,
                     "signals": {"trend": "bullish", "momentum": "bullish"}}
        close, history = 100, []
        for i in range(82):
            if i % 3 == 0:
                close *= 1.04 if i % 2 else .99
            history.append({"close": close})
        symbols = ("ABC",) if triggered else ("ABC", "XYZ")
        screening = [{"symbol": ticker, "sources": ["sp500_rotation"], "events": [], "rank": i, "score": 2 - i / 10,
                      "status": "ranked", "reason": None, "metrics": {}, "fundamentals": {"sector": "Technology"}}
                     for i, ticker in enumerate(symbols, 1)]
        if check_deferred:
            for row in screening:
                row["events"] = [{"source": "deferred_signal", "observed_at": self.now.isoformat()}]
        shortlist = [{**row, "technical": technical, "history": history, "reference": None} for row in screening]
        discovery = {"shortlist": shortlist, "records": screening, "coverage": {"ranked": 2}, "roster": {}, "errors": []}

        test = self

        class Client:
            def call(self, tool, args):
                if tool == "get_earnings_results":
                    return {"results": [{"report": {"date": "2026-10-17"}, "eps": {"actual": "1.2"}}]}
                if tool in {"get_financials", "get_equity_analyst_ratings"}:
                    return {"results": []}
                if tool == "get_equity_price_book":
                    book = {"symbol": args["symbols"][0], "updated_at": test.now.isoformat(),
                            "bids": [{"price": "99.99", "quantity": 100}],
                            "asks": [{"price": "100.01", "quantity": 100}]}
                    return {"books": [book]}
                if tool == "get_equity_quotes":
                    return {"results": [{"quote": {"symbol": symbol, "state": "active",
                                                    "bid_price": "99.99", "ask_price": "100.01",
                                                    "venue_bid_time": test.now.isoformat(),
                                                    "venue_ask_time": test.now.isoformat()}} for symbol in args["symbols"]]}
                if tool == "get_equity_historicals":
                    return {"results": [{"symbol": symbol, "bars": [
                        {"begins_at": "2026-11-17T00:00:00+00:00", "close_price": "100", "session": "reg", "interpolated": False},
                        {"begins_at": "2026-11-18T00:00:00+00:00", "close_price": "101" if symbol == "ABC" else "104",
                         "session": "reg", "interpolated": False}]} for symbol in args["symbols"]]}
                raise AssertionError(f"Unexpected tool {tool}")

        def analyze(kind, candidates, context):
            self.assertEqual((kind, candidates), ("paper", list(symbols)))
            self.assertEqual(context["intraday_trigger"], trigger)
            self.assertEqual(context["ranking_inputs"][0]["forecast_reference"]["price"], "100.00")
            data = {"summary": "ABC warrants an entry, XYZ's thesis is too weak.",
                    "briefs": [proposal("ABC", "thesis", "setup", self.now.date().isoformat())],
                    "decisions": [
                        {"ticker": "ABC", "strategy": "shares", "reason": "setup_supported",
                         "allocation": {"cash_pct": 10, "rationale": "Partial allocation on stronger orders.",
                                        "downside": "Weak demand could reverse the move."},
                         "rationale": "Durable demand with solid relative strength.", "thesis": "Orders follow through.",
                         "alternative": "Stay in cash.", "invalidation": "Evidence that orders declined.",
                         "direction": "up", "expected_underlying_pct": 2, "confidence": .6},
                    ] + ([] if triggered else [
                        {"ticker": "XYZ", "strategy": "pass", "rationale": "Current demand is unconfirmed.",
                         "reason": "weak_signal", "direction": None, "expected_underlying_pct": None, "confidence": None},
                    ])}
            if check_deferred:
                data["forecast_contract"] = FORECAST_CONTRACT
                # Both names are returned. Only ABC has a valid, persisted forecast.
                data["decisions"][0].update(strategy="pass", probability_up=.6,
                    expected_return_range_pct={"low": -2, "high": 4, "coverage": .8},
                    probability_basis="Mixed demand evidence", uncertainty="Few comparable periods",
                    evidence_basis=["Positive trend but limited order history"])
            return data

        client = Client()
        def pre_model_quotes(rows, _, *, extended):
            self.assertTrue(extended)
            for row in rows.values():
                row["forecast_reference"] = {"price": "100.00", "as_of": self.now.isoformat(), "source": "fixture"}
            return rows["ABC"]["forecast_reference"]

        self.queue.deferred_signals.return_value = []
        extended_fixture = (patch("robinhood_review.paper_pipeline._capture_forecast_inputs", side_effect=pre_model_quotes)
                            if overnight else nullcontext())
        archive_fixture = (patch("robinhood_review.forward_experiments.capture", side_effect=archive_error)
                           if archive_error else nullcontext())
        with archive_fixture, patch.dict(os.environ, {"PORTFOLIO_DESK_INTRADAY_MODE": "trade",
                                     "PORTFOLIO_DESK_EXTENDED": "1" if overnight or check_deferred else "0"}), extended_fixture, \
                patch("robinhood_review.paper_pipeline._catalog", return_value=([], [], [], [], {})), \
                patch("robinhood_review.paper_pipeline.load_roster"), \
                patch("robinhood_review.paper_pipeline.discover", return_value=discovery), \
                patch("robinhood_review.paper_pipeline.DecisionJournal",
                      side_effect=lambda path, check: DecisionJournal(path, check=check, clock=self.clock)), \
                patch("robinhood_review.paper_pipeline.datetime", wraps=datetime) as workflow_time, \
                patch("robinhood_review.practice.datetime", wraps=datetime) as quote_time:
            workflow_time.now.side_effect = lambda zone: self.now.astimezone(zone)
            quote_time.now.side_effect = lambda zone: self.now.astimezone(zone)
            snapshot = {"id": 1, "benchmark_as_of": self.now.isoformat()}
            if isinstance(archive_error, LostLease):
                with self.assertRaises(LostLease):
                    run_market_paper(self.queue, job, self.root, client, analyze, book, snapshot, book.summary(), {}, trigger=trigger)
                self.assertEqual(book.summary()["open_positions"], [])
                return
            output = run_market_paper(self.queue, job, self.root, client, analyze, book, snapshot, book.summary(), {}, trigger=trigger)
            if check_deferred:
                self.assertEqual(output["assessment_coverage"]["unavailable"], 1)
                self.assertEqual(output["assessment_coverage"]["investment_passes"], 1)
                self.queue.resolve_deferred.assert_called_once_with(job, ["ABC"], known_at=self.now)
                return
            if archive_error:
                self.assertEqual(output["forward_experiment"]["status"], "archive_unavailable")
            if not overnight:
                repeated = run_market_paper(self.queue, job, self.root, client, analyze, book, snapshot, book.summary(), {}, trigger=trigger)
        if overnight:
            self.assertEqual((output["policy"], output["decision"], output["fill_id"]),
                             (EXTENDED_POLICY, "market_data_unavailable", None))
            self.queue.defer_signal.assert_called_once_with(job, trigger, "overnight_executable_depth_unverified")
            self.assertEqual(book.summary()["open_positions"], [])
            return
        self.assertEqual(output["policy"], INTRADAY_POLICY if triggered else BROAD_POLICY)
        self.assertEqual(output["decision"], "filled")
        self.assertEqual(repeated["fill_id"], output["fill_id"])
        self.assertEqual(len(book.summary()["open_positions"]), 1)
        if triggered:
            return

        self.now += timedelta(days=2)
        reopened = DecisionJournal(self.path, clock=self.clock)
        observed = assess_due(reopened, client)
        self.assertGreater(len(observed["assessments"]), 0)
        reviewed = {record["ticker"]: record for record in reopened.for_job(job["id"], stage="analyst")}
        self.assertEqual(reviewed["ABC"]["disposition"], "accepted")
        self.assertEqual(reviewed["ABC"]["assessments"][0]["market_return_pct"], 1.0)
        self.assertEqual(reviewed["XYZ"]["disposition"], "rejected")
        self.assertEqual(reviewed["XYZ"]["reasons"][0]["code"], "weak_signal")
        self.assertEqual(reviewed["XYZ"]["assessments"][0]["market_return_pct"], 4.0)
        self.assertIsNone(reviewed["XYZ"]["assessments"][0]["direction_correct"])
        self.assertEqual(len(book.summary()["open_positions"]), 1)

        self.now += timedelta(days=1)
        with patch("robinhood_review.practice.datetime", wraps=datetime) as quote_time:
            quote_time.now.side_effect = lambda zone: self.now.astimezone(zone)
            assess_due(reopened, client)
        export = reopened.evaluation_records()
        self.assertEqual(len(export), 1)
        self.assertEqual((export[0]["policy"], export[0]["direction_correct"]), (BROAD_POLICY, 0))
        self.assertLess(export[0]["prediction_at"], export[0]["outcome_at"])


if __name__ == "__main__":
    unittest.main()
