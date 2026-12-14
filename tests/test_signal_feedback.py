"""Durable shadow feedback is descriptive market evidence, not fabricated trading profit."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from robinhood_review.background import main
from robinhood_review.evaluation import chronological_split
from robinhood_review.paper_decisions import DecisionJournal


class SignalFeedbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.now = datetime(2026, 11, 25, 15, 30, tzinfo=timezone.utc)
        self.journal = DecisionJournal(self.directory / "paper-decisions.sqlite3", clock=lambda: self.now)

    def record(self, ticker, stage, disposition="accepted", *, key=None, job="paper-test", evidence=None, **extra):
        return self.journal.record(
            job, key or f"{stage}:{ticker}", source="research", stage=stage, disposition=disposition,
            ticker=ticker, policy="market-and-earnings-v3", model="gpt-6.1-sol",
            reasons=[{"code": "conditional_edge_uncertain", "category": "research", "message": "Recorded test evidence."}],
            evidence=evidence, **extra)

    def test_all_shadow_dispositions_link_original_features_and_actual_bar_outcomes(self):
        originals, signals = {}, {}
        for ticker, disposition in (("AAA", "accepted"), ("BBB", "rejected"), ("CCC", "unavailable")):
            originals[ticker] = self.record(ticker, "quantitative_evidence", evidence={"version": "evidence-v1", "signal": {"samples": 21}})
            self.now += timedelta(seconds=1)
            signals[ticker] = self.record(ticker, "shadow_signal_evaluation", disposition,
                                         evidence={"analysis_version": "evidence-v1", "mode": "shadow"})
        # A later record and a different job must never replace the contemporaneous features.
        self.now += timedelta(hours=1)
        self.record("AAA", "quantitative_evidence", key="late:AAA", evidence={"version": "future-v2"})
        self.record("BBB", "quantitative_evidence", job="different-job", evidence={"version": "wrong-job"})
        self.now = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
        for ticker, price in (("AAA", "104"), ("BBB", "90")):
            for name, horizon in signals[ticker]["horizons"].items():
                self.journal.observe(signals[ticker]["id"], name,
                    start={"price": "100", "as_of": horizon["start_at"]},
                    end={"price": price, "as_of": horizon["target_at"]},
                    benchmark_start={"price": "500", "as_of": horizon["start_at"]},
                    benchmark_end={"price": "510", "as_of": horizon["target_at"]})
        # Read from a fresh instance to demonstrate the records survive a process restart.
        rows = DecisionJournal(self.journal.path, clock=lambda: self.now).signal_evaluation_records()
        self.assertEqual(len(rows), 6)
        self.assertEqual(len({row["id"] for row in rows}), 6)
        for row in rows:
            self.assertEqual(row["feature_record_id"], originals[row["ticker"]]["id"])
            self.assertEqual(row["quantitative_features"]["signal"]["samples"], 21)
            self.assertEqual(row["analysis_version"], "evidence-v1")
            self.assertLessEqual(row["features_as_of"], row["prediction_at"])
            self.assertNotIn("direction_correct", row)
            self.assertNotIn("return_pct", row)
            self.assertNotIn("realized_pnl", row)
            if row["ticker"] == "CCC":
                self.assertEqual(row["disposition"], "unavailable")
                self.assertIsNone(row["market_return_pct"])
                self.assertIsNone(row["outcome_at"])
                self.assertIsNone(row["label_available_at"])
            else:
                self.assertEqual(row["outcome_status"], "observed")
                self.assertEqual(row["market_return_pct"], 4 if row["ticker"] == "AAA" else -10)
                self.assertEqual(row["benchmark_return_pct"], 2)
                self.assertLess(row["prediction_at"], row["outcome_at"])
                self.assertLessEqual(row["outcome_at"], row["label_available_at"])
        split = chronological_split([r for r in rows if r["outcome_status"] == "observed"],
                                    validation_start=self.now + timedelta(days=1),
                                    test_start=self.now + timedelta(days=2))
        self.assertEqual(len(split["train"]), 4)
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--data-dir", str(self.directory), "decision-evidence", "--signals"])
        cli = json.loads(output.getvalue())
        self.assertEqual([row["id"] for row in cli], [row["id"] for row in rows])
        self.assertFalse((self.directory / "automation.sqlite3").exists())

    def test_forecast_export_has_prior_features_versions_and_original_disposition(self):
        feature = self.record("AAA", "quantitative_evidence", evidence={"version": "evidence-v1", "signal": {"samples": 24}})
        self.now += timedelta(seconds=1)
        decision = self.record("AAA", "analyst", "rejected", evidence={"analysis_version": "analyst-v1"},
                               forecast={"direction": "up", "expected_return_pct": "2"},
                               reference_price="100", reference_as_of=self.now,
                               horizon_at=self.now + timedelta(minutes=10))
        self.now += timedelta(seconds=1)
        self.record("AAA", "quantitative_evidence", key="backdated:AAA", evidence={"version": "future-v2"},
                    decision_at=self.now - timedelta(seconds=3))
        self.now += timedelta(minutes=10)
        self.journal.observe(decision["id"], "forecast", start=None,
                             end={"price": "103", "as_of": self.now})
        row, = self.journal.evaluation_records()
        self.assertEqual(row["ticker"], "AAA")
        self.assertEqual(row["disposition"], "rejected")
        self.assertEqual(row["feature_record_id"], feature["id"])
        self.assertEqual(row["features_as_of"], feature["recorded_at"])
        self.assertEqual(row["quantitative_version"], "evidence-v1")
        self.assertEqual(row["analysis_version"], "analyst-v1")
        self.assertTrue(row["direction_correct"])
        self.assertEqual(row["market_return_pct"], 3)
        split = chronological_split([row], validation_start=self.now + timedelta(days=1),
                                    test_start=self.now + timedelta(days=2))
        self.assertEqual(split["train"], [row])


if __name__ == "__main__":
    unittest.main()
