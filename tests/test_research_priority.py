import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from robinhood_review.jobs import JobQueue


class ResearchPriorityTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "automation.sqlite3"
        self.now = datetime.fromisoformat("2026-11-18T08:00:00-05:00")
        self.queue = JobQueue(self.path, clock=lambda: self.now)
        self.queue.initialize()

    def research(self, workflow, stamp):
        self.now = datetime.fromisoformat(stamp)
        with self.queue._write() as db:
            self.queue._enqueue(db, workflow, self.now)
        return self.queue.running(self.queue.claim({workflow}))

    def spend(self, workflow, stamp):
        job = self.research(workflow, stamp)
        self.assertEqual(self.queue.reserve_analysis(job)["status"], "reserved")
        self.queue.complete(job, {"persisted": True})

    def prior_starts(self, count):
        for hour in range(8, 8 + count):
            self.spend("news", f"2026-11-18T{hour:02}:20:00-05:00")

    def probe(self, stamp):
        self.now = datetime.fromisoformat(stamp)
        self.queue.tick(recurring=True, intraday=True)
        return self.queue.running(self.queue.claim({"paper_probe"}))

    def signal(self):
        return {"ticker": "XYZ", "reason": "unusual_volume", "observed_at": self.now.isoformat(),
                "evidence": {"relative_volume": 3.1}}

    def test_optional_admission_holds_capacity_for_both_fixed_research_lanes(self):
        self.prior_starts(5)
        probe = self.probe("2026-11-18T12:55:00-05:00")
        receipt = self.queue.offer_event(probe, self.signal())
        self.assertEqual(receipt["status"], "scheduled_priority")
        self.assertEqual(receipt["retry_at"], "2026-11-18T18:01:00.000000+00:00")
        self.assertEqual([row["workflow"] for row in receipt["scheduled_jobs"]],
                         ["earnings", "news", "paper", "paper"])
        self.assertIsNone(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 5)

        restarted = JobQueue(self.path, clock=lambda: self.now)
        self.assertEqual(restarted.offer_event(probe, self.signal()), receipt)
        # Fixed work can still spend the remaining start; it is never blocked
        # by this optional-only holdback.
        news = self.research("news", "2026-11-18T12:55:00-05:00")
        self.assertEqual(self.queue.reserve_analysis(news)["status"], "reserved")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 6)

    def test_optional_work_can_use_spare_capacity_without_changing_limits(self):
        self.prior_starts(3)
        probe = self.probe("2026-11-18T12:55:00-05:00")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "reserved")
        budget = self.queue.diagnostics()["research_budget"]
        self.assertEqual((budget["used"], budget["optional_used"]), (4, 1))

    def test_fixed_slots_beyond_thirty_minutes_hold_capacity_when_needed(self):
        self.prior_starts(5)
        probe = self.probe("2026-11-18T12:25:00-05:00")
        receipt = self.queue.offer_event(probe, self.signal())
        self.assertEqual(receipt["status"], "scheduled_priority")
        self.assertIsNone(self.queue.claim({"paper_event"}))

    def test_reserved_fixed_execution_is_not_counted_twice_after_restart(self):
        self.prior_starts(2)
        self.spend("news", "2026-11-18T13:00:00-05:00")
        self.spend("earnings", "2026-11-18T13:00:00-05:00")
        self.queue = JobQueue(self.path, clock=lambda: self.now)
        probe = self.probe("2026-11-18T13:00:00-05:00")
        # Four starts were spent. Only the unspent 1:30 paper slot remains
        # protected, leaving exactly one start for this optional event.
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "reserved")

    def test_admission_is_checked_again_when_an_event_reserves_actual_analysis(self):
        self.prior_starts(3)
        probe = self.probe("2026-11-18T12:55:00-05:00")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})
        self.spend("news", "2026-11-18T12:55:00-05:00")
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "scheduled_priority")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 4)

    def test_delayed_fixed_worker_keeps_priority_after_its_exact_due_time(self):
        self.prior_starts(4)
        # These real queued 1:00 executions still need first reservations even
        # after the exact scheduled instant has passed.
        self.now = datetime.fromisoformat("2026-11-18T12:55:00-05:00")
        with self.queue._write() as db:
            for workflow in ("news", "earnings"):
                self.queue._enqueue(db, workflow, datetime.fromisoformat("2026-11-18T13:00:00-05:00"))
        probe = self.probe("2026-11-18T13:05:00-05:00")
        receipt = self.queue.offer_event(probe, self.signal())
        self.assertEqual(receipt["status"], "scheduled_priority")
        self.assertEqual({row["workflow"] for row in receipt["scheduled_jobs"]}, {"paper", "earnings", "news"})

    def test_optional_cannot_consume_budget_needed_by_1330_paper(self):
        for workflow, stamp in (("news", "09:00"), ("earnings", "09:00"), ("paper", "10:30")):
            self.spend(workflow, f"2026-11-18T{stamp}:00-05:00")
        probe = self.probe("2026-11-18T12:55:00-05:00")
        receipt = self.queue.offer_event(probe, self.signal())
        self.assertEqual(receipt["status"], "scheduled_priority")
        self.assertIsNone(self.queue.claim({"paper_event"}))
        # With the optional start withheld, all original fixed starts fit
        # inside six without raising the rolling or optional allowance.
        for workflow, stamp in (("news", "13:00"), ("earnings", "13:00"), ("paper", "13:30")):
            self.spend(workflow, f"2026-11-18T{stamp}:00-05:00")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 6)

    def test_projected_capacity_releases_aged_starts_instead_of_summing_all_future_work(self):
        for workflow, stamp in (("news", "09:00"), ("earnings", "09:00"), ("paper", "10:30"),
                                ("news", "13:00"), ("earnings", "13:00"), ("paper", "13:30")):
            self.spend(workflow, f"2026-11-18T{stamp}:00-05:00")
        probe = self.probe("2026-11-18T14:00:00-05:00")
        self.assertEqual(self.queue.offer_event(probe, self.signal())["status"], "queued")
        self.queue.complete(probe, {"persisted": True})
        event = self.queue.running(self.queue.claim({"paper_event"}))
        self.assertEqual(self.queue.reserve_analysis(event)["status"], "reserved")
        self.queue.complete(event, {"persisted": True})
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 5)
        # The 10:30 start ages out at 15:30; the 13:00 pair ages out at
        # 18:00. Protecting those fixed jobs must not overblock the 14:00 event.
        for workflow, stamp in (("paper", "15:30"), ("news", "18:00"), ("earnings", "18:00")):
            self.spend(workflow, f"2026-11-18T{stamp}:00-05:00")


if __name__ == "__main__":
    unittest.main()
