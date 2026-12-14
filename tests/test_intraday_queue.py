import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from robinhood_review.jobs import JobQueue, LostLease


class IntradayQueueTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "automation.sqlite3"
        self.set_time("2026-11-16T09:34:59-05:00")
        self.queue = JobQueue(self.path, clock=lambda: self.now)
        self.queue.initialize()

    def set_time(self, stamp):
        self.now = datetime.fromisoformat(stamp)

    def probe(self, stamp, *, extended=False):
        self.set_time(stamp)
        self.queue.tick(recurring=True, intraday=True, extended=extended)
        return self.queue.running(self.queue.claim({"paper_probe"}))

    def signal(self, ticker="XYZ", **changes):
        return {"ticker": ticker, "reason": "unusual_volume", "observed_at": self.now.isoformat(),
                "evidence": {"relative_volume": 3.1}, **changes}

    def test_probes_are_opt_in_regular_session_slots_without_restart_backlog(self):
        self.set_time("2026-11-16T09:35:04-05:00")
        self.queue.tick(recurring=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))
        first = self.probe("2026-11-16T09:35:04-05:00")
        self.assertEqual(first["id"], "paper-probe-20261116T143500Z")
        self.assertEqual(first["expires"], "2026-11-16T14:37:00.000000+00:00")
        self.queue.complete(first, {"persisted": True})

        self.set_time("2026-11-16T12:12:00-05:00")
        self.queue = JobQueue(self.path, clock=lambda: self.now)
        self.queue.initialize()
        self.queue.tick(recurring=True, intraday=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))
        probes = [job["id"] for job in self.queue.diagnostics()["recent_jobs"] if job["workflow"] == "paper_probe"]
        self.assertEqual(probes, [first["id"]])
        self.assertTrue(self.queue.diagnostics()["intraday_enabled"])

        self.set_time("2026-11-26T12:55:02-05:00")
        self.queue.tick(recurring=True, intraday=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))
        last = self.probe("2026-11-27T12:55:02-05:00")
        self.assertEqual(last["expires"], "2026-11-27T17:57:00.000000+00:00")
        self.assertEqual(self.queue.offer_event(last, self.signal())["status"], "too_late")
        self.queue.complete(last, {"persisted": True})
        self.set_time("2026-11-27T13:00:04-05:00")
        self.queue.tick(recurring=True, intraday=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))

    def test_trigger_enqueue_is_atomic_and_deduplicates_across_restarts(self):
        probe = self.probe("2026-11-16T09:35:02-05:00")
        signal = self.signal()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: self.queue.offer_event(probe, signal), range(2)))
        self.assertEqual({row["status"] for row in outcomes}, {"queued", "duplicate"})
        self.assertTrue(next(row for row in outcomes if row["status"] == "duplicate")["same_probe"])
        execution_id = outcomes[0]["job_id"]
        self.assertEqual(execution_id, outcomes[1]["job_id"])
        self.assertEqual(execution_id, "paper-event-20261116T143502Z")
        self.assertEqual(self.queue.offer_event(probe, self.signal("ABC"))["status"], "pending")
        self.queue.complete(probe, {"persisted": True})
        with self.assertRaises(LostLease):
            self.queue.offer_event(probe, self.signal("ABC"))

        self.queue = JobQueue(self.path, clock=lambda: self.now)
        self.queue.initialize()
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.event_for(event), {"ticker": "XYZ", "reason": "unusual_volume",
                                                       "observed_at": "2026-11-16T14:35:02.000000+00:00",
                                                       "session_date": "2026-11-16", "evidence": {"relative_volume": 3.1}})
        with closing(sqlite3.connect(self.path)) as db, self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
            db.execute("UPDATE paper_event_triggers SET ticker='ABC'")
        self.queue.complete(event, {"persisted": True})
        later = self.probe("2026-11-16T09:45:01-05:00")
        self.assertEqual(self.queue.offer_event(later, self.signal())["status"], "duplicate")
        self.assertEqual(self.queue.offer_event(later, self.signal("ABC"))["status"], "cooldown")
        self.queue.complete(later, {"persisted": True})
        later = self.probe("2026-11-16T10:10:02-05:00")
        self.assertEqual(self.queue.offer_event(later, self.signal("ABC"), cooldown_minutes=60)["status"], "cooldown")
        self.assertEqual(self.queue.offer_event(later, self.signal("ABC"))["status"], "queued")

    def test_event_budget_has_daily_limit_and_persists_usage_backoff(self):
        for index, clock in enumerate(("09:35", "10:05", "10:35", "11:05")):
            probe = self.probe(f"2026-11-16T{clock}:03-05:00")
            self.assertEqual(self.queue.offer_event(probe, self.signal(f"X{index}"))["status"], "queued")
            self.queue.complete(probe, {"persisted": True})
            event = self.queue.running(self.queue.claim({"paper_event"}))
            if index == 3:
                until = self.queue.defer_event_research(event)
            self.queue.complete(event, {"persisted": True})
        later = self.probe("2026-11-16T11:40:03-05:00")
        self.assertEqual(self.queue.offer_event(later, self.signal("X4"))["status"], "usage_backoff")
        self.queue.complete(later, {"persisted": True})
        self.assertEqual(self.queue.diagnostics()["event_budget"]["usage_backoff_until"], until)
        later = self.probe("2026-11-16T12:10:03-05:00")
        self.assertEqual(self.queue.offer_event(later, self.signal("X4"))["status"], "daily_limit")
        self.assertEqual(self.queue.diagnostics()["event_budget"]["events_queued"], 4)

    def test_probe_priority_and_event_paper_lane_and_staleness(self):
        probe = self.probe("2026-11-16T10:30:02-05:00")
        old = self.now - timedelta(minutes=11)
        future = self.now + timedelta(seconds=1)
        for observed in (old, future):
            self.assertEqual(self.queue.offer_event(probe, self.signal(observed_at=observed))["status"], "stale")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})

        self.set_time("2026-11-16T10:35:01-05:00")
        self.queue.tick(recurring=True, intraday=True)
        workflows = {"paper_probe", "paper", "paper_event"}
        second = self.queue.claim(workflows)
        self.assertEqual(second["workflow"], "paper_probe")
        paper = self.queue.running(self.queue.claim(workflows))
        self.assertEqual(paper["workflow"], "paper")
        self.assertIsNone(self.queue.claim({"paper_event"}))

        self.set_time("2026-11-16T10:40:04-05:00")
        self.queue.tick(recurring=True, intraday=True)
        self.queue.complete(paper, {"persisted": True})
        self.assertIsNone(self.queue.claim({"paper_event"}))
        status = self.queue.diagnostics()["workflows"]["paper_event"]
        self.assertEqual(status["last_run"]["state"], "missed")

    def test_extended_opt_in_uses_ten_minute_slots_and_one_trading_overnight_checkpoint(self):
        self.set_time("2026-11-15T20:10:04-05:00")
        self.queue.tick(recurring=True, intraday=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))
        evening = self.probe("2026-11-15T20:10:05-05:00", extended=True)
        self.assertEqual(evening["id"], "paper-probe-20261116T011000Z")
        self.assertEqual(self.queue.offer_event(evening, self.signal())["status"], "outside_session")
        receipt = self.queue.offer_event(evening, self.signal(), extended=True)
        self.assertEqual(receipt["status"], "queued")
        self.queue.complete(evening, {"persisted": True})
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.event_for(event)["session_date"], "2026-11-16")
        self.queue.complete(event, {"persisted": True})

        self.set_time("2026-11-16T00:05:04-05:00")
        self.queue.tick(recurring=True, intraday=True, extended=True)
        self.assertIsNone(self.queue.claim({"paper_probe"}))
        probe = self.probe("2026-11-16T01:00:04-05:00", extended=True)
        self.assertEqual(probe["id"], "paper-probe-20261116T060000Z")
        checkpoint = self.queue.running(self.queue.claim({"overnight_checkpoint"}))
        self.assertEqual(checkpoint["id"], "overnight_checkpoint-20261116T060000Z")
        with self.assertRaises(LostLease):
            self.queue.reserve_analysis(checkpoint)
        self.queue.complete(checkpoint, {"persisted": True})
        self.queue.tick(recurring=True, intraday=True, extended=True)
        self.assertIsNone(self.queue.claim({"overnight_checkpoint"}))
        state = self.queue.diagnostics()
        self.assertTrue(state["extended_enabled"])
        self.assertEqual(state["workflows"]["overnight_checkpoint"]["next_eastern"], "2026-11-17T01:00-05:00")

    def research(self, workflow):
        with self.queue._write() as db:
            self.queue._enqueue(db, workflow, self.now.replace(microsecond=0))
        return self.queue.running(self.queue.claim({workflow}))

    @patch("robinhood_review.jobs.workflow_definitions", return_value={})
    def test_rolling_research_budget_across_lanes_and_event_retries(self, _fixed_slots):
        # Isolate the shared rolling cap and retry rules. Real fixed-slot
        # protection is exercised separately in test_research_priority.py.
        limits = {"total": 2, "optional": 1, "window_seconds": 18000}
        self.queue = JobQueue(self.path, clock=lambda: self.now, research_limits=limits)
        probe = self.probe("2026-11-16T09:35:02-05:00")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertTrue(self.queue.reserve_analysis(event)["allowed"])
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "already_reserved")
        self.queue.fail(event, "Transient test failure", retry=True)
        self.now += timedelta(seconds=15)
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "event_already_spent")
        self.queue.complete(event, {"persisted": True})

        probe = self.probe("2026-11-16T10:10:04-05:00")
        denied = self.queue.offer_event(probe, self.signal("ABC"))
        self.assertEqual(denied["status"], "optional_budget")
        self.assertEqual(denied["retry_at"], "2026-11-16T19:35:02.000000+00:00")
        paper = self.research("paper")
        self.assertTrue(self.queue.reserve_analysis(paper)["allowed"])
        news = self.research("news")
        self.assertEqual(self.queue.reserve_analysis(news)["status"], "local_budget")
        reset = self.queue.defer_event_research(paper, seconds=60)
        new_queue = JobQueue(self.path, clock=lambda: self.now, research_limits=limits)
        self.assertEqual(new_queue.reserve_analysis(news), {"status": "usage_backoff", "allowed": False, "retry_at": reset})
        budget = new_queue.diagnostics()["research_budget"]
        self.assertEqual((budget["used"], budget["optional_used"]), (2, 1))
        self.queue.complete(news, {"persisted": True})
        self.queue.complete(paper, {"persisted": True})
        self.now += timedelta(hours=5)
        self.assertTrue(new_queue.reserve_analysis(self.research("news"))["allowed"])

    def test_deferred_signals_are_review_only_expire_and_cannot_repeat_in_session(self):
        probe = self.probe("2026-11-16T09:35:04-05:00")
        signal = self.signal()
        self.assertEqual(self.queue.defer_signal(probe, signal, "optional_budget")["status"], "deferred")
        self.assertEqual(self.queue.defer_signal(probe, self.signal(reason="material_news"), "usage_backoff")["status"], "duplicate")
        self.assertEqual(self.queue.defer_signal(probe, self.signal("ABC"), "usage_backoff")["status"], "deferred")
        self.assertIsNone(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.diagnostics()["deferred_signal_count"], 2)
        queued = self.queue.deferred_signals()
        self.assertEqual({row["ticker"] for row in queued}, {"XYZ", "ABC"})
        self.assertEqual(next(row for row in queued if row["ticker"] == "XYZ")["deferred_for"], "optional_budget")
        with self.assertRaises(LostLease):
            self.queue.resolve_deferred(probe, ["XYZ"])
        paper = self.research("paper")
        self.assertEqual(self.queue.resolve_deferred(paper, ["XYZ"]), 1)
        self.assertEqual([row["ticker"] for row in self.queue.deferred_signals()], ["ABC"])
        self.assertEqual(self.queue.deferred_signals(self.now + timedelta(hours=24)), [])

    def test_provider_backoff_retains_an_already_queued_event(self):
        probe = self.probe("2026-11-16T09:35:04-05:00")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        news = self.research("news")
        self.queue.defer_event_research(news)
        self.assertIsNone(self.queue.claim({"paper_event"}))
        signal, = self.queue.deferred_signals()
        self.assertEqual((signal["ticker"], signal["deferred_for"]), ("XYZ", "usage_backoff"))
        self.assertEqual(signal["evidence"], {"relative_volume": 3.1})

    def test_a_deferred_signal_arriving_during_research_remains_pending(self):
        probe = self.probe("2026-11-16T09:35:04-05:00")
        cutoff = self.now
        self.queue.defer_signal(probe, self.signal("OLD"), "usage_backoff")
        self.now += timedelta(seconds=2)
        # Even an older observation can first reach the queue after capture.
        self.queue.defer_signal(probe, self.signal("NEW", observed_at=cutoff.isoformat()), "usage_backoff")
        paper = self.research("paper")
        self.assertEqual(self.queue.resolve_deferred(paper, ["OLD", "NEW"], known_at=cutoff), 1)
        self.assertEqual([item["ticker"] for item in self.queue.deferred_signals()], ["NEW"])


if __name__ == "__main__":
    unittest.main()
