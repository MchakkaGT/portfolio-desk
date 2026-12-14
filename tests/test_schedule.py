import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

from robinhood_review.schedule import Schedule, definitions, render


class DesktopScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "local.sqlite3"
        self.now = datetime.fromisoformat("2026-11-13T08:55:00-05:00")
        self.guard = Schedule(self.db, clock=lambda: self.now)

    def advance(self, timestamp):
        self.now = datetime.fromisoformat(timestamp)

    def test_inert_staging_does_not_write(self):
        self.assertEqual(self.guard.claim("news")["decision"], "disarmed")
        self.assertFalse(self.guard.status()["news"]["armed"])
        self.assertFalse(self.db.exists())

    def test_atomic_duplicate_claim_and_finish(self):
        self.guard.arm("news")
        self.advance("2026-11-13T09:05:00-05:00")
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(lambda _: self.guard.claim("news"), range(2)))
        self.assertEqual(sorted(r["decision"] for r in attempts), ["already_claimed", "run"])
        run = next(r for r in attempts if r["decision"] == "run")
        self.assertEqual(self.guard.check("news", run["token"]), {"decision": "run"})
        self.guard.finish("news", run["token"], "ok")
        self.assertEqual(self.guard.claim("news")["decision"], "already_claimed")
        self.assertEqual(self.guard.status()["news"]["runs"][0]["status"], "ok")
        self.assertNotIn("token", repr(self.guard.status()))

    def test_early_cli_waits_for_exact_slot_without_claiming_first(self):
        self.guard.arm("news")

        def wait(seconds):
            self.assertEqual(seconds, 300)
            self.assertEqual(self.guard.claim("news"), {"decision": "outside_slot"})
            self.assertEqual(self.guard.status()["news"]["runs"], [])
            self.advance("2026-11-13T09:00:00-05:00")

        run = self.guard.claim_for_cli("news", wait=wait)
        self.assertEqual(run["decision"], "run")
        self.assertEqual(run["slot_eastern"], "2026-11-13T09:00-05:00")

    def test_cli_does_not_wait_when_disarmed_or_outside_early_window(self):
        wait = Mock()
        self.assertEqual(self.guard.claim_for_cli("news", wait=wait), {"decision": "disarmed"})
        self.assertFalse(self.db.exists())
        self.guard.arm("paper")
        self.assertEqual(self.guard.claim_for_cli("news", wait=wait), {"decision": "disarmed"})
        self.advance("2026-11-13T10:24:59-05:00")
        self.assertEqual(self.guard.claim_for_cli("paper", wait=wait), {"decision": "outside_slot"})
        wait.assert_not_called()

    def test_early_cli_claims_concurrently_only_once(self):
        self.guard.arm("news")
        ready = Barrier(2, action=lambda: self.advance("2026-11-13T09:00:00-05:00"), timeout=5)
        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(lambda _: self.guard.claim_for_cli("news", wait=lambda _: ready.wait()), range(2)))
        self.assertEqual(sorted(run["decision"] for run in attempts), ["already_claimed", "run"])

    def test_early_cli_rechecks_arming_after_wait(self):
        self.guard.arm("news")

        def wait(_):
            self.guard.disarm("news")
            self.advance("2026-11-13T09:00:00-05:00")

        self.assertEqual(self.guard.claim_for_cli("news", wait=wait), {"decision": "disarmed"})
        self.assertEqual(self.guard.status()["news"]["runs"], [])

    def test_early_cli_cannot_claim_a_later_slot_if_the_host_sleeps(self):
        self.guard.arm("news")

        def wait(_):
            self.advance("2026-11-13T13:05:00-05:00")

        self.assertEqual(self.guard.claim_for_cli("news", wait=wait), {"decision": "outside_slot"})
        runs = self.guard.status()["news"]["runs"]
        self.assertEqual([run["status"] for run in runs], ["waiting", "missed"])

    def test_cross_task_overlap_and_missed_run(self):
        for key in ("weekly", "news"):
            self.guard.arm(key)
        self.advance("2026-11-13T18:05:00-05:00")
        run = self.guard.claim("news")
        self.advance("2026-11-13T18:35:00-05:00")
        self.assertEqual(self.guard.claim("weekly")["decision"], "another_workflow_running")
        self.advance("2026-11-13T19:16:00-05:00")
        self.assertEqual(self.guard.check("news", run["token"]), {"decision": "stop"})
        self.assertEqual(self.guard.claim("weekly")["decision"], "outside_slot")
        self.assertEqual(self.guard.status()["weekly"]["runs"][0]["status"], "missed")
        self.assertEqual(self.guard.status()["news"]["runs"][0]["status"], "incomplete")

    def test_render_exact_platform_runner_and_eastern_dst(self):
        self.assertEqual(definitions()["paper"]["times_eastern"], ["10:30", "13:30", "15:30"])
        prompt = render("paper", "windows", r"C:\Users\Test\Portfolio Desk")
        self.assertIn(r"& .\.venv\Scripts\python.exe scripts/run_module.py", prompt)
        self.assertIn(r"C:\Users\Test\Portfolio Desk", prompt)
        self.assertNotIn("{{", prompt)
        self.advance("2026-07-13T08:55:00-04:00")
        self.guard.arm("news")
        self.advance("2026-07-13T13:02:00+00:00")
        result = self.guard.claim("news")
        self.assertEqual(result["slot_eastern"], "2026-07-13T09:00-04:00")


if __name__ == "__main__":
    unittest.main()
