import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from robinhood_review.intraday_store import IntradayStore
from robinhood_review.job_workflows import WorkflowError, run_workflow
from robinhood_review.jobs import JobQueue
from robinhood_review.paper import PaperBook
from robinhood_review.paper_decisions import DecisionJournal


class IntradayWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime.fromisoformat("2026-11-17T11:45:00-05:00")
        self.queue = JobQueue(self.root / "automation.sqlite3", clock=lambda: self.now)
        self.queue.initialize()
        self.book = PaperBook(self.root / "paper.sqlite3", clock=lambda: self.now)
        self.book.configure("30000")

    def probe(self):
        self.queue.tick(recurring=True, intraday=True)
        return self.queue.running(self.queue.claim({"paper_probe"}))

    def market(self):
        end = self.now.replace(second=0, microsecond=0)
        bar_start = end - timedelta(minutes=5)
        return {"bars": [{"ticker": ticker, "start_at": bar_start.isoformat(),
                          "completed_at": end.isoformat(), "open": "100", "high": "103", "low": "99",
                          "close": "102", "volume": 1000} for ticker in ("ABC", "SPY")],
                "window_start": bar_start.isoformat(), "window_end": end.isoformat(),
                "coverage": {"requested": 1, "qualified": 1}, "criteria": {"minimum_relative_volume": 1.8},
                "records": [{"symbol": "ABC", "status": "qualified"}], "errors": [],
                "events": [{"ticker": "ABC", "window_start": bar_start.isoformat(), "window_end": end.isoformat(),
                            "direction": "up", "score": 2, "tags": ["company_relative_move"], "evidence": {"return_pct": 2}}]}

    def run_probe(self, job, client, *, mode="trade"):
        @contextmanager
        def connect(*_):
            yield client

        def analyze(*_):
            raise AssertionError("Market collection must not invoke the research model.")

        with patch.dict(os.environ, {"PORTFOLIO_DESK_INTRADAY_MODE": mode}), \
                patch("robinhood_review.intraday._focus", return_value=([], [], {}, [])), \
                patch("robinhood_review.intraday.load_roster", return_value=SimpleNamespace(expired=False, symbols=("ABC",), source={})), \
                patch("robinhood_review.intraday.collect", return_value=self.market()), \
                patch("robinhood_review.intraday.GuardedBook", return_value=self.book), \
                patch("robinhood_review.intraday.datetime", wraps=datetime) as monitor_time, \
                patch("robinhood_review.practice.datetime", wraps=datetime) as quote_time:
            monitor_time.now.side_effect = quote_time.now.side_effect = lambda zone: self.now.astimezone(zone)
            output = run_workflow(self.queue, job, self.root, connect=connect, analyze=analyze)
        self.queue.complete(job, output)
        return output

    def test_probe_saves_real_shaped_bars_and_triggers_durable_research_with_no_model(self):
        job = self.probe()
        result = self.run_probe(job, object())
        self.assertEqual(result["bars_saved"], 2)
        reopened = JobQueue(self.queue.path, clock=lambda: self.now)
        event = reopened.running(reopened.claim({"paper_event"}))
        self.assertEqual(event["id"], result["queued_event"])
        self.assertEqual(reopened.event_for(event)["ticker"], "ABC")
        receipt, = DecisionJournal(self.root / "paper-decisions.sqlite3").for_job(job["id"])
        self.assertEqual(receipt["evidence"]["queued_execution"], event["id"])
        self.assertEqual(IntradayStore(self.root / "intraday.sqlite3").latest_coverage()["inserted"], 2)
        self.assertEqual(self.book.summary()["open_positions"], [])

    def test_conflicting_canonical_bar_does_not_trigger_research(self):
        archive = IntradayStore(self.root / "intraday.sqlite3")
        bar = self.market()["bars"][0]
        archive.record("replay-fixture", [{**bar, "volume": 700}], requested_symbols=["ABC"])
        job = self.probe()
        output = self.run_probe(job, object())
        self.assertEqual(output["bar_conflicts"], 1)
        self.assertEqual(output["event_dispositions"], {"canonical_bar_conflict": 1})
        self.assertIsNone(self.queue.claim({"paper_event"}))

    def test_delayed_latest_bar_retries_without_losing_earlier_observations(self):
        job = self.probe()
        data = self.market()
        # The expected latest candle has not arrived but the previous one still has study value.
        for bar in data["bars"]:
            for field in ("start_at", "completed_at"):
                bar[field] = (datetime.fromisoformat(bar[field]) - timedelta(minutes=5)).isoformat()
        data["window_start"] = data["bars"][0]["start_at"]
        data["events"] = []
        with patch.object(self, "market", return_value=data):
            with self.assertRaisesRegex(WorkflowError, "latest completed intraday bar") as error:
                self.run_probe(job, object(), mode="monitor")
        archive = IntradayStore(self.root / "intraday.sqlite3")
        self.assertEqual(archive.latest_coverage()["inserted"], 2)
        self.queue.fail(job, str(error.exception), retry=True)
        self.now += timedelta(seconds=15)
        retry = self.queue.running(self.queue.claim({"paper_probe"}))
        self.assertEqual(retry["id"], job["id"])
        self.assertEqual(self.run_probe(retry, object(), mode="monitor")["latest_bar_symbols"], 2)

    def test_trigger_requires_its_full_bar_window_in_archive(self):
        data = self.market()
        invalid = {**data["bars"][0], "volume": 0.5}
        for field in ("start_at", "completed_at"):
            invalid[field] = (datetime.fromisoformat(invalid[field]) - timedelta(minutes=5)).isoformat()
        data["window_start"] = invalid["start_at"]
        data["bars"].append(invalid)
        with patch.object(self, "market", return_value=data):
            output = self.run_probe(self.probe(), object())
        self.assertEqual(output["latest_bar_symbols"], 2)
        self.assertEqual(output["event_dispositions"], {"bar_archive_incomplete": 1})
        self.assertIsNone(self.queue.claim({"paper_event"}))

    def test_stop_runs_between_deep_jobs_and_rejects_stale_quote(self):
        self.now -= timedelta(minutes=10)
        prediction = self.book.predict({"symbol": "ABC", "strategy": "fixture shares", "direction": "up",
                                        "thesis": "Test position", "horizon_days": 1, "exit_plan": "2% stop",
                                        "stop_loss_pct": "2", "evidence": {"fixture": True},
                                        "instrument": {"kind": "stock", "symbol": "ABC"}})
        self.book.open(prediction["id"], {"instrument_id": "ABC", "bid": "99.9", "ask": "100.00",
                                          "as_of": self.now.isoformat(), "source": "fixture"}, 1)
        self.now += timedelta(minutes=10)
        current = self

        class Client:
            def call(self, tool, args):
                if tool == "get_equity_quotes":
                    stamp = current.now.isoformat()
                    return {"results": [{"quote": {"symbol": "SPY", "state": "active", "bid_price": "729",
                                                    "ask_price": "731", "venue_bid_time": stamp, "venue_ask_time": stamp}}]}
                if tool == "get_equity_price_book":
                    stamp = (current.now - self.delay).isoformat()
                    return {"books": [{"symbol": "ABC", "updated_at": stamp, "bids": [{"price": "95", "quantity": 8}],
                                       "asks": [{"price": "95.10", "quantity": 8}]}]}
                raise AssertionError(tool)

        client = Client()
        client.delay = timedelta(minutes=3)
        stale = self.run_probe(self.probe(), client, mode="monitor")
        self.assertEqual(stale["positions"]["closed"], [])
        self.assertEqual(stale["positions"]["unavailable"][0]["reason"], "Quote is stale.")
        self.assertEqual(len(self.book.summary()["open_positions"]), 1)

        self.now += timedelta(minutes=5)
        client.delay = timedelta(0)
        fresh = self.run_probe(self.probe(), client, mode="monitor")
        self.assertEqual(len(fresh["positions"]["closed"]), 1)
        self.assertEqual(self.book.summary()["closed_trades"], 1)
        self.assertEqual(self.book.summary()["realized_pnl"], "-5.00")
        self.assertIsNone(self.queue.claim({"paper_event"}))


if __name__ == "__main__":
    unittest.main()
