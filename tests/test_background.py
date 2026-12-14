import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from robinhood_review.background import launch, serve, work
from robinhood_review.codex_mcp import CodexMcp, CodexMcpError
from robinhood_review.job_workflows import run_workflow
from robinhood_review.jobs import JobQueue, LostLease, TIMEOUT
from robinhood_review.history import list_snapshots, save_snapshot
from robinhood_review.paper import PaperBook
from robinhood_review.practice import benchmark_quote


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = datetime.fromisoformat("2026-11-13T12:59:00-05:00")
        self.queue = JobQueue(self.root / "automation.sqlite3", clock=lambda: self.now)
        self.queue.initialize()

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)

    def test_incomplete_comparison_is_a_failed_job_without_retry(self):
        with self.queue._write() as db:
            self.queue._enqueue(db, "paper_compare", self.now)
        job = self.queue.claim({"paper_compare"})
        with patch("robinhood_review.background.run_workflow", return_value={"persisted": True, "comparison": "incomplete"}):
            work(self.queue, job, self.root)
        with self.queue._write() as db:
            row = db.execute("SELECT state,error FROM jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(row["state"], "failed")
        self.assertIn("partial results", row["error"])
        self.assertIsNone(self.queue.claim({"paper_compare"}))

    def test_benchmark_waits_for_small_clock_skew_but_rejects_invalid_stamps(self):
        quote = {"as_of": (self.now + timedelta(milliseconds=500)).isoformat(),
                 "bid": "599", "ask": "601", "source": "fixture"}
        with patch("robinhood_review.practice.observed_quote", return_value=quote), \
                patch("robinhood_review.practice.datetime", wraps=datetime) as clock, \
                patch("robinhood_review.practice.sleep") as wait:
            clock.now.side_effect = lambda _zone: self.now
            wait.side_effect = lambda seconds: self.advance(seconds=seconds)
            self.assertEqual(benchmark_quote(None)["as_of"], quote["as_of"])
            wait.assert_called_once_with(0.5)
            quote["as_of"] = (self.now + timedelta(seconds=3)).isoformat()
            with self.assertRaisesRegex(ValueError, "future"):
                benchmark_quote(None)
            quote["as_of"] = (self.now - timedelta(seconds=121)).isoformat()
            with self.assertRaisesRegex(ValueError, "stale"):
                benchmark_quote(None)
            wait.assert_called_once()

    def due(self):
        self.queue.tick(recurring=True)
        self.advance(minutes=1)
        self.queue.tick(recurring=True)

    def test_holiday_paper_slots_are_filtered_without_changing_other_workflows(self):
        self.now = datetime.fromisoformat("2026-11-25T19:00:00-05:00")
        with self.queue._write() as db:
            historical = self.queue._enqueue(db, "paper", self.now - timedelta(days=1))
            db.execute("UPDATE jobs SET state='failed',ended=?,error='Historical failure' WHERE id=?",
                       (self.now.isoformat(), historical))
        self.queue.tick(recurring=True)
        self.advance(days=1)
        self.queue.tick(recurring=True)
        with self.queue._write() as db:
            rows = db.execute("SELECT workflow,COUNT(*) FROM jobs WHERE scheduled>=? GROUP BY workflow",
                              ("2026-11-26T05:00:00",)).fetchall()
            history = dict(db.execute("SELECT state,error FROM jobs WHERE id=?", (historical,)).fetchone())
        self.assertEqual({row[0]: row[1] for row in rows}, {"news": 3, "earnings": 3})
        self.assertEqual(history, {"state": "failed", "error": "Historical failure"})
        self.assertEqual(self.queue.diagnostics()["workflows"]["paper"]["next_eastern"],
                         "2026-11-27T10:30-05:00")

    def test_early_close_filters_paper_slots_and_budget_priority(self):
        self.now = datetime.fromisoformat("2026-11-27T08:00:00-05:00")
        self.queue.tick(recurring=True)
        self.advance(hours=11)
        self.queue.tick(recurring=True)
        with self.queue._write() as db:
            rows = db.execute("SELECT workflow,scheduled FROM jobs ORDER BY scheduled").fetchall()
        paper = [datetime.fromisoformat(row[1]).astimezone(self.now.tzinfo).strftime("%H:%M")
                 for row in rows if row[0] == "paper"]
        self.assertEqual(paper, ["10:30"])
        self.assertEqual(sum(row[0] == "news" for row in rows), 3)
        self.assertEqual(sum(row[0] == "earnings" for row in rows), 3)
        self.assertEqual(sum(row[0] == "weekly" for row in rows), 1)
        self.now = datetime.fromisoformat("2026-11-27T13:01:00-05:00")
        with self.queue._write() as db:
            protected = self.queue._scheduled_analysis(db, self.now, timedelta(hours=5))
        self.assertFalse(any(row["workflow"] == "paper" for row in protected))
        self.assertEqual(self.queue.diagnostics()["workflows"]["paper"]["next_eastern"],
                         "2026-11-30T10:30-05:00")

    def test_normal_trading_day_keeps_all_three_paper_slots(self):
        self.now = datetime.fromisoformat("2026-11-30T08:00:00-05:00")
        self.queue.tick(recurring=True)
        self.advance(hours=8)
        self.queue.tick(recurring=True)
        with self.queue._write() as db:
            slots = db.execute("SELECT scheduled FROM jobs WHERE workflow='paper' ORDER BY scheduled").fetchall()
        self.assertEqual([datetime.fromisoformat(row[0]).astimezone(self.now.tzinfo).strftime("%H:%M") for row in slots],
                         ["10:30", "13:30", "15:30"])

    def test_early_trigger_and_overlapping_workers(self):
        overlapping = {key: {"weekdays": [4], "times_eastern": ["13:00"]}
                       for key in ("paper", "news", "earnings", "weekly")}
        with patch("robinhood_review.jobs.workflow_definitions", return_value=overlapping):
            self.queue.tick(recurring=True)
            self.assertIsNone(self.queue.claim({"paper", "news"}))
            self.due()
        news = self.queue.claim({"news"})
        self.queue.running(news)
        earnings = self.queue.claim({"earnings"})
        weekly = self.queue.claim({"weekly"})
        self.queue.running(earnings)
        self.queue.running(weekly)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda _: self.queue.claim({"paper"}), range(2)))
        self.assertEqual(sum(j is not None for j in jobs), 1)
        paper = next(j for j in jobs if j)
        self.queue.running(paper)
        self.queue.fail(news, "Temporary upstream error.", retry=False)
        self.queue.check(paper)
        self.queue.check(earnings)
        self.queue.check(weekly)
        self.queue.complete(paper, {"persisted": True, "benchmark_id": 1})
        status = self.queue.diagnostics()["workflows"]
        self.assertEqual(status["paper"]["health"], "working")
        self.assertEqual(status["news"]["health"], "failed")

    def test_crash_recovery_fences_old_attempt_and_never_duplicates_slot(self):
        self.due()
        first = self.queue.claim({"news"})
        self.queue.running(first)
        self.advance(seconds=TIMEOUT["news"] + 16)
        self.queue = JobQueue(self.queue.path, clock=lambda: self.now)
        self.queue.initialize()
        self.queue.tick(recurring=True)
        with self.assertRaises(LostLease):
            self.queue.complete(first, {"persisted": True})
        self.assertIsNone(self.queue.claim({"news"}))
        self.advance(seconds=15)
        second = self.queue.claim({"news"})
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["lease"], second["lease"])
        self.assertEqual(second["attempt"], 2)
        self.queue.running(second)
        self.queue.complete(second, {"persisted": True})
        self.queue.tick(recurring=True)
        self.assertIsNone(self.queue.claim({"news"}))

    def test_mcp_auth_failure_and_transient_retry_are_distinct(self):
        self.due()
        job = self.queue.claim({"news"})
        with patch("robinhood_review.background.run_workflow", side_effect=CodexMcpError("temporary", retryable=True)):
            work(self.queue, {"id": job["id"], "lease": job["lease"]}, self.root)
        self.assertEqual(self.queue.diagnostics()["workflows"]["news"]["health"], "retry_pending")
        self.advance(seconds=15)
        job = self.queue.claim({"news"})
        with patch("robinhood_review.background.run_workflow", side_effect=CodexMcpError("authorization unavailable")):
            work(self.queue, job, self.root)
        self.assertEqual(self.queue.diagnostics()["workflows"]["news"]["health"], "failed")

    def test_actual_cold_worker_handles_missing_dependency(self):
        queue = JobQueue(self.queue.path)
        due = datetime.now(timezone.utc).replace(microsecond=0)
        with queue._write() as db:
            queue._enqueue(db, "paper_check", due)
        job = queue.claim({"paper_check"})
        with patch.dict("os.environ", {"PORTFOLIO_DESK_CODEX": str(self.root / "missing.exe")}):
            child = launch(queue, job, self.root)
            self.assertEqual(child.wait(timeout=10), 0)
        status = queue.diagnostics()["workflows"]["paper_check"]
        self.assertEqual(status["health"], "failed")
        self.assertIn("existing absolute executable", status["last_failure"]["detail"])

    def test_supervisor_records_worker_process_crash(self):
        queue = JobQueue(self.queue.path)
        due = datetime.now(timezone.utc).replace(microsecond=0)
        with queue._write() as db:
            queue._enqueue(db, "paper_check", due)

        def crash(queue, job, directory):
            queue.running(job)
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])

        with patch("robinhood_review.background.launch", side_effect=crash):
            serve(queue, self.root, recurring=False, duration=0.5, poll_seconds=0.03)
        status = queue.diagnostics()["workflows"]["paper_check"]
        self.assertEqual(status["health"], "retry_pending")
        self.assertIn("exit 7", status["last_failure"]["detail"])

    def test_weekly_retry_reuses_capture_and_saves_comparison(self):
        self.advance(hours=5, minutes=30)
        self.queue.tick(recurring=True)
        self.advance(minutes=1)
        self.queue.tick(recurring=True)
        job = self.queue.claim({"weekly"})
        job = self.queue.running(job)
        fixture = {"account_value": "1000", "account_last4": "ABCD", "currency": "USD",
                   "equities": {"price_basis": "close", "close_date": "2026-11-13", "positions": [
                       {"symbol": "XYZ", "type": "long", "estimated_account_weight_pct": "10"}]}}
        path = self.root / "portfolio-history.sqlite3"
        save_snapshot(fixture, path=path, captured_at=self.now - timedelta(days=7))
        fixture["equities"]["positions"][0]["estimated_account_weight_pct"] = "12"
        first = save_snapshot(fixture, path=path, execution_id=job["id"])
        self.queue.fail(job, "digest failure after committed capture", retry=False)
        self.queue.retry_failed(job["id"])
        job = self.queue.running(self.queue.claim({"weekly"}))

        @contextmanager
        def connect(*_):
            yield None

        with patch("robinhood_review.job_workflows.account_for", return_value={"account_number": "ABCD"}), \
                patch("robinhood_review.job_workflows.get_snapshot", return_value=fixture), \
                patch("robinhood_review.job_workflows.get_realized", return_value={}):
            result = run_workflow(self.queue, job, self.root, connect=connect)
        self.assertEqual(result["snapshot_id"], first["id"])
        self.assertEqual(len(list_snapshots(path=path)), 2)
        self.assertGreater(result["digest_id"], 0)

    def test_cold_mcp_round_trip_durable_result_and_restart(self):
        due = self.now + timedelta(seconds=1)
        self.queue.enqueue_check(due)
        self.advance(seconds=1)
        job = self.queue.claim({"paper_check"})
        book = PaperBook(self.root / "paper.sqlite3")
        book.configure("30000")
        # A real subprocess speaks the same app-server protocol using synthetic quotes.
        fixture = self.root / "fake_codex.py"
        fixture.write_text('''
import datetime, json, sys
for line in sys.stdin:
    req = json.loads(line)
    if 'id' not in req:
        continue
    result = {}
    if req['method'] == 'thread/start':
        result = {'thread': {'id': 'isolated'}}
    elif req['method'] == 'mcpServer/tool/call':
        tool = req['params']['tool']
        t = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if tool == 'get_equity_quotes':
            rows = [{'quote': {'symbol': 'SPY', 'state': 'active', 'bid_price': '599', 'ask_price': '601',
                                'venue_bid_time': t, 'venue_ask_time': t}}]
        else:
            assert tool == 'get_earnings_calendar'
            rows = []
        result = {'structuredContent': {'data': {'results': rows}}}
    print(json.dumps({'id': req['id'], 'result': result}), flush=True)
''', encoding="utf-8")
        real_popen = subprocess.Popen

        def fake_popen(*args, **kwargs):
            import sys
            return real_popen([sys.executable, str(fixture)], **kwargs)

        @contextmanager
        def connect(queue, job):
            with CodexMcp("synthetic-test", timeout=3) as client:
                yield client

        self.queue.running(job)
        with patch("robinhood_review.codex_mcp.subprocess.Popen", side_effect=fake_popen), \
                patch("robinhood_review.practice.in_regular_session", return_value=True):
            saved = run_workflow(self.queue, job, self.root, connect=connect)
            again = run_workflow(self.queue, job, self.root, connect=connect)
        self.assertEqual(again["benchmark_id"], saved["benchmark_id"])
        self.queue.complete(job, saved)
        reopened = PaperBook(book.path)
        self.assertEqual(reopened.saved_snapshot(job["id"])["id"], saved["benchmark_id"])
        self.assertEqual(len(reopened.summary()["equity_history"]), 1)
        self.assertEqual(reopened.summary()["closed_trades"], 0)
        self.assertEqual(JobQueue(self.queue.path, clock=lambda: self.now).diagnostics()["workflows"]
                         ["paper_check"]["health"], "working")

    def test_concurrent_predictions_and_fills_share_one_opportunity(self):
        when = datetime.fromisoformat("2026-11-13T14:00:00-05:00")
        book = PaperBook(self.root / "paper.sqlite3", clock=lambda: when)
        book.configure("30000")
        data = {"symbol": "XYZ", "strategy": "fixture", "direction": "up", "thesis": "Test",
                "horizon_days": 1, "exit_plan": "Timed", "evidence": {"fixture": True},
                "instrument": {"kind": "stock", "symbol": "XYZ"}, "opportunity_key": "earnings:XYZ:2026-11-13"}
        quote = {"instrument_id": "XYZ", "bid": "9", "ask": "10", "as_of": when.isoformat(), "source": "fixture"}

        def decide(_):
            prediction = book.predict(data)
            try:
                book.open(prediction["id"], quote, 1, practice_limits=True)
            except ValueError as exc:
                self.assertIn("already", str(exc))
            return prediction["id"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = set(pool.map(decide, range(8)))
        self.assertEqual(len(ids), 1)
        state = book.summary()
        self.assertEqual(len(state["predictions"]), 1)
        self.assertEqual(len(state["open_positions"]), 1)
        self.assertEqual(state["cash"], "29990.00")
        with closing(sqlite3.connect(book.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='open'").fetchone()[0], 1)
        position = state["open_positions"][0]["id"]
        when += timedelta(minutes=1)
        quote = {**quote, "as_of": when.isoformat(), "bid": "11", "ask": "12"}

        def close(_):
            try:
                book.close(position, quote)
            except ValueError as exc:
                self.assertIn("already closed", str(exc))

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(close, range(8)))
        state = book.summary()
        self.assertEqual(state["closed_trades"], 1)
        self.assertEqual(state["realized_pnl"], "1.00")


if __name__ == "__main__":
    unittest.main()
