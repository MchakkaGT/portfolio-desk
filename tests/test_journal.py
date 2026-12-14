import json
import os
import stat
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from robinhood_review import journal


class DecisionJournalTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "private" / "journal.sqlite3"

    def run_command(self, day, *args):
        output, error = StringIO(), StringIO()
        now = datetime.fromisoformat(f"{day}T11:00:00").replace(tzinfo=journal.EASTERN)
        with patch.object(journal, "_now", return_value=now):
            with redirect_stdout(output), redirect_stderr(error):
                status = journal.main(["--db", str(self.db), *args])
        return status, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

    def record(self, day, symbol, action, review_on, *extra):
        status, result, error = self.run_command(
            day, "record", symbol, action, "--thesis", "Review updated revenue guidance.",
            "--invalidation", "Reported guidance below the prior range.", "--review-on", review_on, *extra,
        )
        self.assertEqual(status, 0, error)
        return str(result["decision_id"])

    def test_read_only_commands_do_not_create_a_journal(self):
        self.assertEqual(self.run_command("2026-11-12", "list"), (0, [], ""))
        self.assertFalse(self.db.exists())

    def test_due_review_and_observation_are_separate_from_trade_pnl(self):
        decision = self.record("2026-11-12", "wdc", "pass", "2026-11-16", "--reference-price", "200")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertEqual(self.run_command("2026-11-15", "list", "--status", "due"), (0, [], ""))
        _, due, _ = self.run_command("2026-11-16", "list", "--status", "due")
        self.assertEqual([row["symbol"] for row in due], ["WDC"])
        self.assertEqual(self.run_command(
            "2026-11-16", "review", decision, "--notes", "Waited for results as planned.",
            "--observed-price", "220", "--process", "followed",
        )[0], 0)
        _, reviewed, _ = self.run_command("2026-11-17", "list", "--status", "reviewed")
        review = reviewed[0]["reviews"][0]
        self.assertEqual(review["asset_price_move_pct"], "10.00")
        self.assertIsNone(review["realized_pnl"])

    def test_scorecard_excludes_hindsight_and_counts_each_decision_once(self):
        current = self.record("2026-11-12", "WDC", "buy", "2026-11-14", "--risk-usd", "30")
        historical = self.record("2026-11-12", "NVDA", "buy", "2026-11-04", "--decided-on", "2026-11-01")
        for decision, day, assessment in (
            (current, "2026-11-13", "deviated"),
            (historical, "2026-11-13", "followed"),
            (current, "2026-11-15", "mixed"),
        ):
            self.assertEqual(self.run_command(
                day, "review", decision, "--notes", "Recorded the review.",
                "--process", assessment, "--realized-pnl", "-10",
            )[0], 0)
        _, result, _ = self.run_command("2026-11-15", "scorecard")
        counts = result["monthly_cohorts"]["2026-11"]
        self.assertEqual(counts["prospective"], 1)
        self.assertEqual(counts["retrospective"], 1)
        self.assertEqual(counts["due_prospective_reviews_logged_by_deadline"], 1)
        self.assertEqual(counts["prospective_process_assessments"], {"followed": 0, "mixed": 1, "deviated": 0})
        self.assertEqual(counts["prospective_with_reported_realized_pnl"], 1)

    def test_rejects_future_or_predating_observations(self):
        decision = self.record("2026-11-12", "WDC", "hold", "2026-11-16")
        for observed_on in ("2026-11-11", "2026-11-13"):
            with self.subTest(observed_on=observed_on):
                status, _, error = self.run_command(
                    "2026-11-12", "review", decision, "--notes", "Observation.",
                    "--observed-on", observed_on,
                )
                self.assertEqual(status, 1)
                self.assertIn("Observation date", error)
        _, result, _ = self.run_command("2026-11-12", "list")
        self.assertEqual(result[0]["reviews"], [])
