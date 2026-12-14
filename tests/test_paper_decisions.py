import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from robinhood_review.paper_decisions import BAR_ATTEMPTS, DecisionJournal, assess_due
from robinhood_review.evaluation import chronological_split


class DailyBars:
    def __init__(self, rows=()):
        self.calls = []
        self.rows = list(rows)

    def call(self, tool, args):
        if tool != "get_equity_historicals":
            raise AssertionError(f"Unexpected tool: {tool}")
        self.calls.append(args)
        return {"results": self.rows}


def bar(day, price, *, interpolated=False):
    return {"begins_at": f"{day}T00:00:00Z", "close_price": str(price),
            "interpolated": interpolated, "session": "reg"}


class PaperDecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "paper-decisions.sqlite3"
        self.now = datetime(2026, 11, 25, 15, 30, tzinfo=timezone.utc)
        self.journal = DecisionJournal(self.path, clock=lambda: self.now)

    def record(self, **extra):
        terms = {"source": "earnings", "stage": "screen", "disposition": "pass", "ticker": "XYZ",
                 "policy": "earnings-v1", "model": "gpt-6.1-sol",
                 "reasons": [{"code": "wide_spread", "category": "risk", "message": "Spread exceeded the cap.",
                              "threshold": "0.50%", "observed": "0.80%"}],
                 "evidence": {"sources": [{"url": "https://ir.example.com/results"}],
                              "contributing_sources": ["earnings", "news"]}}
        return self.journal.record("scheduled-job", "screen:XYZ", **{**terms, **extra})

    def test_retry_and_concurrent_writer_preserve_original_decision(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(lambda _: self.record()["id"], range(12)))
        self.assertEqual(len(set(ids)), 1)
        self.now += timedelta(hours=1)
        retry = self.record(disposition="filled")
        self.assertEqual(retry["disposition"], "pass")
        self.assertEqual(retry["reasons"][0]["observed"], "0.80%")
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("UPDATE decisions SET disposition='filled'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("INSERT OR REPLACE INTO decisions SELECT * FROM decisions")
        counts = self.journal.summary()
        self.assertEqual(counts["decision_count"], 1)
        self.assertEqual(counts["by_reason_category"], {"risk": 1})
        self.assertEqual(counts["by_source"], {"earnings": 1})

    def test_expired_lease_rolls_back_initialization_and_decision(self):
        checks = 0

        def check():
            nonlocal checks
            checks += 1
            if checks >= 4:
                raise RuntimeError("lease expired")

        self.journal = DecisionJournal(self.path, check=check, clock=lambda: self.now)
        with self.assertRaisesRegex(RuntimeError, "lease expired"):
            self.record()
        self.assertEqual(self.journal.summary()["decision_count"], 0)

    def test_exact_bar_horizons_observe_a_pass_without_grading_it(self):
        prediction = self.record()
        horizons = prediction["horizons"]
        self.assertEqual(horizons["1_session"]["target_at"], "2026-11-27T18:00:00.000000+00:00")
        self.assertEqual(horizons["5_sessions"]["target_at"], "2026-12-03T21:00:00.000000+00:00")
        self.now = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
        broker = DailyBars([
            {"symbol": "XYZ", "bars": [bar("2026-11-25", 100), bar("2026-11-27", 104), bar("2026-12-03", 90)]},
            {"symbol": "SPY", "bars": [bar("2026-11-25", 500), bar("2026-11-27", 510), bar("2026-12-03", 525)]},
        ])
        result = assess_due(self.journal, broker)
        self.assertEqual([r["horizon"] for r in result["assessments"]], ["1_session", "5_sessions"])
        self.assertEqual(broker.calls[0]["symbols"], ["XYZ", "SPY"])
        self.assertFalse(assess_due(self.journal, broker)["assessments"])
        summary = self.journal.summary()
        one, five = summary["recent"][0]["assessments"]
        self.assertEqual((one["market_return_pct"], one["benchmark_return_pct"], one["active_return_pp"]), (4, 2, 2))
        self.assertEqual(five["market_return_pct"], -10)
        self.assertIsNone(one["direction_correct"])
        self.assertEqual(summary["metrics"]["direction_sample_size"], 0)

    def test_missing_or_interpolated_target_never_substitutes_an_adjacent_bar(self):
        self.record()
        self.now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)
        broker = DailyBars([{"symbol": "XYZ", "bars": [bar("2026-11-25", 100),
            bar("2026-11-27", 104, interpolated=True), bar("2026-11-30", 110)]}])
        for _ in range(BAR_ATTEMPTS):
            self.assertEqual(assess_due(self.journal, broker)["unavailable"], 1)
            self.assertEqual(assess_due(self.journal, broker)["unavailable"], 0)
            self.now += timedelta(days=1)
        self.assertEqual(assess_due(self.journal, broker)["unavailable"], 0)
        self.assertEqual(len(broker.calls), BAR_ATTEMPTS)
        self.assertEqual(self.journal.summary()["unobserved_due_count"], 1)

    def test_declared_forecast_uses_its_own_reference_and_rejects_price_after_window(self):
        recorded = self.record(forecast={"direction": "up", "expected_return_pct": 2},
                               horizon_at=self.now + timedelta(minutes=10),
                               reference_price="100", reference_as_of=self.now - timedelta(seconds=300))
        self.now += timedelta(minutes=13)
        with self.assertRaisesRegex(ValueError, "permitted window"):
            self.journal.observe(recorded["id"], "forecast", start=None, end={"price": 105, "as_of": self.now})
        self.now -= timedelta(minutes=2)
        scored = self.journal.observe(recorded["id"], "forecast", start={"price": 80, "as_of": self.now},
                                      end={"price": 99, "as_of": self.now})
        metrics = self.journal.summary()["metrics"]
        self.assertEqual(metrics["direction_sample_size"], 1)
        self.assertEqual(metrics["direction_correct"], 0)
        self.assertEqual(metrics["mean_absolute_magnitude_error_pp"], 1)
        self.assertEqual(scored["absolute_return_error_pp"], 3)
        exported, = self.journal.evaluation_records()
        self.assertEqual(exported["features_as_of"], recorded["decision_at"])
        self.assertFalse(exported["direction_correct"])
        self.assertEqual(exported["market_return_pct"], -1)
        split = chronological_split([exported], validation_start=self.now + timedelta(days=1),
                                    test_start=self.now + timedelta(days=2))
        self.assertEqual(split["train"], [exported])

    def test_learning_cohorts_omit_private_rows_and_arbitrary_labels(self):
        reasons = [{"code": "INTERNAL_TICKER_TAG", "category": "weak_signal", "message": "Confidential signal details."}]
        common = {"stage": "analyst", "disposition": "rejected", "source": "earnings", "policy": "market-and-earnings-v3",
                  "model": "gpt-6.1-sol", "reasons": reasons, "evidence": {"note": "private message"}}
        for run in range(2):
            for symbol in ("ABC", "EXA", "DEMO", "TEST", "ZZZ"):
                job = f"paper-20261125T1{run}3000Z"
                self.journal.record(job, f"attempt:1:analyst:{symbol}", ticker=symbol, **common)
                self.journal.record(job, f"attempt:2:analyst:{symbol}", ticker=symbol, **common)
        self.journal.record("paper-20261125T143000Z", "holding:PRIVATE", ticker="PRIVATE", **{**common, "source": "holding"})
        self.journal.record("paper_check-20261125T153000Z", "check:PSEUDO", ticker="PSEUDO", **common)
        evidence = self.journal.learning_evidence()
        self.assertEqual(evidence["counts"], {"records": 10, "jobs": 2, "distinct_candidates": 5})
        self.assertEqual(evidence["by_source"][0]["source"], "earnings")
        self.assertEqual(evidence["by_reason"][0]["reason"], "other")
        self.assertEqual(evidence["by_stage_disposition"][0]["stage"], "analyst")
        self.assertIsNone(evidence["forecasts"]["direction_accuracy"])
        encoded = json.dumps(evidence)
        for private in ("ABC", "PRIVATE", "PSEUDO", "INTERNAL_TICKER_TAG", "Confidential signal details", "private message"):
            self.assertNotIn(private, encoded)

    def test_latest_dashboard_samples_different_stages_and_reports_unavailable_forecast(self):
        job = "paper-20261125T153000Z"
        common = {"source": "earnings", "policy": "market-and-earnings-v3", "ticker": "XYZ",
                  "reasons": [{"code": "model_pass", "message": "Weak signal."}]}
        deadline = self.now + timedelta(minutes=5)
        self.journal.record(job, "analyst:XYZ", stage="analyst", disposition="rejected",
                            forecast={"direction": "flat"}, horizon_at=deadline,
                            reference_price="100", reference_as_of=self.now, **common)
        for index in range(6):
            self.journal.record(job, f"screen:{index}", stage="quantitative_screen", disposition="skipped", **common)
        self.journal.record("news-20261125T153000Z", "brief", stage="brief_validation", disposition="accepted", **common)
        self.now = deadline + timedelta(minutes=3)
        panel = self.journal.dashboard(per_stage=2)
        self.assertEqual(panel["job_id"], job)
        self.assertEqual(panel["record_count"], 7)
        self.assertEqual(len(panel["recent"]), 3)
        analyst, = self.journal.for_job(job, stage="analyst")
        self.assertEqual(analyst["horizons"]["forecast"]["status"], "unavailable")

    def test_private_evidence_and_nonpublic_links_are_refused(self):
        with self.assertRaisesRegex(ValueError, "public fields"):
            self.record(evidence={"account_number": "sensitive"})
        for url in ("file:///home/private", "https://me:secret@public.example/",
                    "https://127.0.0.1/", "https://data.example/path?token=private"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "public HTTPS"):
                self.record(evidence={"sources": [{"url": url}]})
        self.assertEqual(self.journal.summary()["decision_count"], 0)


if __name__ == "__main__":
    unittest.main()
