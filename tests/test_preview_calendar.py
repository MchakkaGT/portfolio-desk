"""Inclusive preview dates remain broker-confirmed through the final allowed day."""

import os
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from robinhood_review.job_workflows import _paper, _submit_paper_prediction, audit_briefs, preview_calendar_days
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_pipeline import RunJournal, _catalog
from robinhood_review.paper_policy import BROAD_POLICY, POLICY, event_window


NOW = datetime.fromisoformat("2026-11-30T10:30:00-05:00")
REPORT = {"date": "2026-12-03", "timing": "am", "verified": True}


class CalendarFeed:
    def __init__(self, report=None):
        self.report = report or dict(REPORT)
        self.calls = []

    def call(self, tool, args):
        if tool != "get_earnings_calendar":
            raise AssertionError(f"Unexpected market request: {tool}")
        self.calls.append(args)
        start = date.fromisoformat(args["start_date"])
        end = start + timedelta(days=args["days"])
        rows = [{"symbol": "XYZ", "report": self.report, "eps": {"actual": None, "estimate": "1"}}]
        return {"results": [row for row in rows if start <= date.fromisoformat(row["report"]["date"]) < end]}


def preview():
    return {"ticker": "XYZ", "kind": "earnings", "event_id": "preview", "event_date": REPORT["date"],
            "title": "Confirmed results on the final allowed preview date", "summary": "Results and guidance will test demand.",
            "evidence": ["The issuer confirms the date."], "risks": ["Guidance could disappoint."],
            "invalidation": "Demand weakens.", "watch_next": ["Read the confirmed results."],
            "decision_context": {key: "Documented company and event context."
                                 for key in ("company_name", "business", "expectations", "upside", "downside", "takeaway")},
            "sources": [{"role": "primary", "label": "Issuer", "url": "https://issuer.example/report",
                         "finding": "Confirms the report date."},
                        {"role": "independent", "label": "Independent coverage", "url": "https://coverage.example/report",
                         "finding": "Examines expectations and risks.", "stance": "mixed"}]}


class PreviewCalendarTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.job = {"id": "paper-20261130T153000Z", "workflow": "paper", "attempt": 1}
        self.journal = DecisionJournal(self.directory / "paper-decisions.sqlite3", clock=lambda: NOW)
        self.run = RunJournal(self.journal, self.job)

    def test_catalog_covers_final_preview_day_without_weakening_date_match(self):
        feed = CalendarFeed()
        with patch("robinhood_review.paper_pipeline.account_for", return_value={"account_number": "fixture"}), \
                patch("robinhood_review.paper_pipeline.pages", return_value=[]):
            _, _, _, calendar, events = _catalog(feed, self.run, NOW, [], [])
        self.assertEqual(feed.calls[0]["days"], 4)
        self.assertEqual(calendar[0]["report"]["date"], "2026-12-03")
        matched = {symbol: event["report"]["date"] for symbol, event in events.items()}
        saved, counts = audit_briefs(self.journal, self.job, {"briefs": [preview()]}, ["XYZ"], NOW.date(),
                                     policy=BROAD_POLICY, kind=None, calendar_dates=matched,
                                     save=lambda brief: {"id": 1, **brief})
        self.assertEqual(counts, {"accepted": 1})
        self.assertEqual(len(saved), 1)
        mismatch_job = {**self.job, "id": "paper-date-mismatch"}
        saved, counts = audit_briefs(self.journal, mismatch_job, {"briefs": [preview()]}, ["XYZ"], NOW.date(),
                                     policy=BROAD_POLICY, kind=None, calendar_dates={"XYZ": "2026-12-02"},
                                     save=lambda _: self.fail("A broker date mismatch must not save."))
        self.assertEqual((saved, counts), ([], {"broker_calendar_mismatch": 1}))

    def test_day_count_uses_existing_inclusive_brief_bounds(self):
        self.assertEqual(preview_calendar_days(NOW.date()), 4)
        with patch("robinhood_review.job_workflows.brief_date_ranges", return_value={
            "earnings_preview": {"earliest": "2026-11-30", "latest": "2026-12-05"}}):
            self.assertEqual(preview_calendar_days(NOW.date()), 6)

    def test_legacy_earnings_discovery_includes_the_same_final_day(self):
        (self.directory / "paper.sqlite3").touch()
        feed = CalendarFeed()
        book = Mock()
        book.saved_snapshot.return_value = {"id": 1, "benchmark_as_of": NOW.isoformat()}
        book.summary.return_value = {"open_positions": []}
        metrics = {"technicals": {"last_close": 100}, "market_spy": {"last_close": 500},
                   "earnings_history": {"events": [{"reaction_pct": x} for x in (-2, -1, 2, 3)]},
                   "fundamentals": {"results": [{"symbol": "XYZ", "market_date": NOW.date().isoformat()}]}}
        with patch("robinhood_review.job_workflows.GuardedBook", return_value=book), \
                patch("robinhood_review.job_workflows.review_closed_trades", return_value={"learning_context": {"cohorts": []}}), \
                patch("robinhood_review.job_workflows.list_research", return_value=[]), \
                patch("robinhood_review.job_workflows.stock_analysis", return_value=metrics), \
                patch("robinhood_review.job_workflows.datetime", wraps=datetime) as workflow_time, \
                patch("robinhood_review.market.datetime", wraps=datetime) as market_time, \
                patch.dict(os.environ, {"PORTFOLIO_DESK_REVIEWED_ENTRY_POLICY": POLICY}):
            workflow_time.now.return_value = market_time.now.return_value = NOW
            output = _paper(Mock(), {**self.job, "workflow": "paper_check"}, self.directory, feed,
                            lambda *_: {"summary": "Waiting is reasonable.", "briefs": [], "paper": {"strategy": "pass"}})
        self.assertEqual(feed.calls[0]["days"], 4)
        self.assertEqual(output["candidate_tickers"], ["XYZ"])

    def test_legacy_submission_revalidates_the_final_day_and_requires_confirmation(self):
        window = event_window(REPORT, NOW)
        prediction = {"id": 1, "symbol": "XYZ", "strategy": "earnings shares", "model_version": POLICY,
                      "evidence": {"execution": {"earnings_at": window["release_bound"]},
                                   "entry_deadline": window["entry_deadline"], "event_date": REPORT["date"],
                                   "report_timing": "am", "technicals": {}}}
        with patch("robinhood_review.job_workflows.datetime", wraps=datetime) as workflow_time, \
                patch("robinhood_review.market.datetime", wraps=datetime) as market_time, \
                patch("robinhood_review.job_workflows.enter", return_value={"validation": {"reasons": []}, "fill": {"id": 7}}) as enter:
            workflow_time.now.return_value = market_time.now.return_value = NOW
            feed = CalendarFeed()
            result = _submit_paper_prediction(Mock(), prediction, feed)
            self.assertEqual((feed.calls[0]["days"], result["status"]), (4, "filled"))
            enter.assert_called_once()
            enter.reset_mock()
            result = _submit_paper_prediction(Mock(), prediction, CalendarFeed({**REPORT, "verified": False}))
            self.assertEqual(result["status"], "blocked")
            enter.assert_not_called()
