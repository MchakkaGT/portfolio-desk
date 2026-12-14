import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from robinhood_review.research_audit import audit, failure_code


AS_OF = "2026-11-19T02:00:00Z"
OLD = "paper-20261118T183000Z"


class ResearchAuditTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.decisions = self.root / "paper-decisions.sqlite3"
        self.jobs = self.root / "automation.sqlite3"
        with closing(sqlite3.connect(self.decisions)) as db, db:
            db.executescript("""
                CREATE TABLE decisions(id INTEGER PRIMARY KEY,job_id TEXT,case_key TEXT,recorded_at TEXT,
                    ticker TEXT,source TEXT,stage TEXT,disposition TEXT,data TEXT);
                CREATE TABLE assessments(decision_id INTEGER,horizon TEXT,recorded_at TEXT);
            """)
        with closing(sqlite3.connect(self.jobs)) as db, db:
            db.executescript("""
                CREATE TABLE jobs(id TEXT PRIMARY KEY,workflow TEXT,scheduled TEXT,attempt INTEGER,ended TEXT,error TEXT);
                CREATE TABLE job_log(seq INTEGER PRIMARY KEY,id TEXT,at TEXT,attempt INTEGER,state TEXT,detail TEXT);
            """)

    def job(self, job=OLD, *, workflow="paper", stamp="2026-11-18T18:30:00Z", attempt=1, error=None, ended=None):
        with closing(sqlite3.connect(self.jobs)) as db, db:
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)", (job, workflow, stamp, attempt, ended, error))

    def log(self, state, detail=None, *, job=OLD, stamp="2026-11-18T18:33:01Z", attempt=1):
        with closing(sqlite3.connect(self.jobs)) as db, db:
            db.execute("INSERT INTO job_log(id,at,attempt,state,detail) VALUES(?,?,?,?,?)",
                       (job, stamp, attempt, state, detail))

    def decision(self, ticker="XYZ", *, job=OLD, stamp="2026-11-18T18:33:00Z", disposition="rejected",
                 reason="weak_signal", strategy="pass", rationale="The edge is unconfirmed.",
                 stage="analyst", attempt=1, forecast=None):
        data = {"policy": "market-and-earnings-v3", "model": "gpt-6.1-sol",
                "reasons": [{"code": reason, "message": rationale}],
                "evidence": {"strategy": strategy, "rationale": rationale}, "forecast": forecast}
        with closing(sqlite3.connect(self.decisions)) as db, db:
            return db.execute("INSERT INTO decisions(job_id,case_key,recorded_at,ticker,source,stage,disposition,data) VALUES(?,?,?,?,?,?,?,?)",
                              (job, f"attempt:{attempt}:{stage}:{ticker}", stamp, ticker, "research", stage,
                               disposition, json.dumps(data))).lastrowid

    def report(self, **kwargs):
        return audit(self.decisions, self.jobs, as_of=kwargs.pop("as_of", AS_OF), **kwargs)

    def test_production_events_newer_and_diagnostics_are_separate(self):
        self.job()
        self.decision()
        self.job("paper-event-20261118T190000Z", workflow="paper_event")
        self.decision(job="paper-event-20261118T190000Z", reason="missing_data")
        self.job("paper_check-20261118T190000Z", workflow="paper_check")
        self.decision(job="paper_check-20261118T190000Z")
        self.job("paper-20261119T153000Z", stamp="2026-11-19T15:30:00Z")
        self.decision(job="paper-20261119T153000Z", stamp="2026-11-19T15:33:00Z")
        cohorts = self.report(as_of="2026-11-20T02:00:00Z")["cohorts"]
        self.assertEqual([cohorts[key]["finalist_review_records"] for key in
                          ("original_regular", "newer_regular", "production_events", "diagnostic_or_unverified")], [1, 1, 1, 1])
        self.assertEqual(cohorts["production_events"]["categories"], {"data_limited_ai_pass": 1})
        self.assertEqual(self.report()["cohorts"]["newer_regular"]["finalist_review_records"], 0)

    def test_failure_uses_cutoff_and_attempt_log_not_later_mutable_job_error(self):
        self.job(attempt=2, error="Codex research usage limit was reached.", ended="2026-11-20T18:34:00Z")
        self.decision(disposition="unavailable", reason="research_dependency_unavailable", strategy=None)
        self.log("failed", "Model research deferred by local_budget.")
        self.log("failed", "Codex research usage limit was reached.", stamp="2026-11-20T18:34:00Z", attempt=2)
        cohort = self.report()["cohorts"]["original_regular"]
        self.assertEqual(cohort["technical_failure_candidate_counts"], {"local_research_budget": 1})
        self.assertEqual(cohort["reviews"][0]["technical_evidence_source"], "job_log")
        self.assertEqual(cohort["reviews"][0]["attempt"], 1)

    def test_unknown_failure_is_not_promoted_to_known_technical_cause(self):
        self.job(error="Codex research usage limit was reached.", ended="2026-11-20T18:34:00Z")
        self.decision(disposition="unavailable", strategy=None)
        cohort = self.report()["cohorts"]["original_regular"]
        self.assertEqual(cohort["categories"], {"unavailable_cause_unconfirmed": 1})
        self.assertEqual(cohort["technical_failure_candidate_counts"], {"technical_cause_unknown": 1})

    def test_data_gap_annotations_preserve_recorded_investment_reason(self):
        self.job()
        self.decision(reason="conflicting_evidence",
                      rationale="Current intraday volume is absent and unverified option costs prevent a trade.")
        cohort = self.report()["cohorts"]["original_regular"]
        self.assertEqual(cohort["categories"], {"investment_ai_pass": 1})
        row, = cohort["reviews"]
        self.assertEqual(row["recorded_reason_codes"], ["conflicting_evidence"])
        self.assertIn("current_volume_unavailable", row["data_gap_annotations"])
        self.assertIn("option_pricing_unverified", row["data_gap_annotations"])

    def test_retries_have_separate_records_but_not_independent_candidate_count(self):
        self.job(attempt=2)
        self.decision(disposition="unavailable", reason="research_dependency_unavailable", strategy=None)
        self.log("retry_pending", "Research timed out.")
        accepted = self.decision(stamp="2026-11-18T18:35:00Z", disposition="accepted", reason="model_proposed_entry",
                                 strategy="shares", attempt=2, forecast={"direction": "up", "confidence": .6})
        with closing(sqlite3.connect(self.decisions)) as db, db:
            db.execute("INSERT INTO assessments VALUES(?,?,?)", (accepted, "forecast", "2026-11-19T01:00:00Z"))
            db.execute("INSERT INTO assessments VALUES(?,?,?)", (accepted, "5_sessions", "2026-11-25T21:00:00Z"))
        cohort = self.report()["cohorts"]["original_regular"]
        self.assertEqual((cohort["finalist_review_records"], cohort["unique_job_candidates"]), (2, 1))
        self.assertEqual(cohort["forecast_coverage"], {"forecast_declared": 1, "confidence_recorded": 1, "forecast_scored": 1})
        self.assertEqual(cohort["technical_failure_candidate_counts"], {"timeout": 1})
        self.assertEqual(cohort["reviews"][-1]["market_observation_horizons"], [])

    def test_future_execution_does_not_make_historical_validator_coverage(self):
        self.job()
        self.decision()
        self.decision(stage="execution", disposition="accepted", reason="filled", strategy="shares", stamp="2026-11-19T15:00:00Z")
        self.assertEqual(self.report()["cohorts"]["original_regular"]["execution_validator_records"], 0)
        self.assertEqual(self.report(as_of="2026-11-20T02:00:00Z")["cohorts"]["original_regular"]["execution_validator_records"], 1)

    def test_audit_does_not_change_databases_or_create_missing_paths(self):
        self.job()
        self.decision()
        before = [hashlib.sha256(path.read_bytes()).digest() for path in (self.jobs, self.decisions)]
        self.assertTrue(self.report()["read_only"])
        self.assertEqual(before, [hashlib.sha256(path.read_bytes()).digest() for path in (self.jobs, self.decisions)])
        missing = self.root / "missing.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            audit(self.decisions, missing, as_of=AS_OF)
        self.assertFalse(missing.exists())

    def test_naive_cutoff_and_failure_classifier(self):
        with self.assertRaises(ValueError):
            self.report(as_of="2026-11-18T21:00:00")
        expected = {"Codex usage limit was reached": "provider_usage_limit", "MCP timed out during initialize": "timeout",
                    "Unauthorized 401": "authentication", "queue saturated": "rate_limit_or_backpressure",
                    "stopped with KeyError": "implementation_error", "connection failed": "connection_or_transport"}
        self.assertEqual({text: failure_code(text) for text in expected}, expected)

    def test_stage_funnel_deduplicates_retry_and_preserves_failure_receipts(self):
        self.job(attempt=2)
        self.decision(stage="research_readiness", disposition="accepted", reason="research_inputs_available")
        self.decision(disposition="unavailable", reason="research_dependency_unavailable", strategy=None)
        self.decision(attempt=2, stamp="2026-11-18T18:35:00Z", reason="weak_signal")
        self.decision(ticker=None, stage="research_input", reason="no_brief_proposed", disposition="skipped")
        stages = self.report()["production_funnel"]["stages"]
        self.assertEqual(stages["analyst"]["receipt_records"], 2)
        self.assertEqual(stages["analyst"]["unique_job_candidates"], 1)
        self.assertEqual(stages["analyst"]["unique_attempt_candidates"], 2)
        self.assertEqual(stages["analyst"]["latest_dispositions"], {"rejected": 1})
        self.assertEqual(stages["analyst"]["latest_reason_counts"], {"weak_signal": 1})
        self.assertEqual(stages["research_input"]["unique_job_candidates"], 0)
        self.assertEqual(stages["research_input"]["non_candidate_receipt_records"], 1)
        self.assertEqual(self.report()["cohorts"]["original_regular"]["finalist_review_records"], 2)

    def test_funnel_excludes_diagnostics_from_production(self):
        self.job()
        self.decision()
        self.job("manual-check", workflow="paper_check")
        self.decision(job="manual-check", ticker="DIAG")
        report = self.report()
        self.assertEqual(report["production_funnel"]["stages"]["analyst"]["unique_tickers"], 1)
        self.assertEqual(report["all_saved_funnel"]["stages"]["analyst"]["unique_tickers"], 2)
        self.assertFalse(report["virtual_ledger"]["available"])

    def test_forecast_metrics_are_cutoff_safe_and_not_trade_profit(self):
        self.job()
        first = self.decision(forecast={"direction": "up", "confidence": .6})
        second = self.decision(ticker="ABC", forecast={"direction": "down", "confidence": .5})
        third = self.decision(ticker="DEF", forecast={"direction": "up", "confidence": .6})
        with closing(sqlite3.connect(self.decisions)) as db, db:
            db.execute("ALTER TABLE assessments ADD COLUMN data TEXT")
            for id_, target in ((first, "2026-11-18T21:00:00Z"), (second, "2026-11-18T21:00:00Z"),
                                (third, "2026-11-20T21:00:00Z")):
                db.execute("UPDATE decisions SET data=json_set(data,'$.horizons.forecast.target_at',?) WHERE id=?", (target, id_))
            db.execute("UPDATE decisions SET data=json_set(data,'$.evidence.judgment_version','balanced-test-v1') WHERE id=?", (first,))
            outcome = {"direction_correct": True, "market_return_pct": 2., "benchmark_return_pct": 1.,
                       "absolute_return_error_pp": .5, "absolute_magnitude_error_pp": .5,
                       "up_probability_brier": .16, "return_interval_covered": True}
            db.execute("INSERT INTO assessments VALUES(?,?,?,?)", (first, "forecast", "2026-11-18T22:00:00Z", json.dumps(outcome)))
            db.execute("INSERT INTO assessments VALUES(?,?,?,?)", (second, "forecast", "2026-11-20T22:00:00Z", json.dumps(outcome)))
        metrics = self.report()["production_forecasts"]
        self.assertEqual(metrics["statuses"], {"scored": 1, "due_missing": 1, "pending": 1})
        self.assertEqual(metrics["direction"]["sample_count"], 1)
        self.assertEqual(metrics["direction"]["accuracy"], 1)
        self.assertEqual(metrics["mean_absolute_return_error_pp"]["mean"], .5)
        self.assertNotIn("trading_profit", metrics)
        self.assertEqual(metrics["by_judgment_version"]["unknown"]["declared_records"], 2)
        self.assertEqual(metrics["by_judgment_version"]["balanced-test-v1"]["direction_accuracy"], 1)

    def test_ledger_is_cutoff_safe_read_only_and_does_not_include_shadow(self):
        self.job()
        ledger = self.root / "paper.sqlite3"
        with closing(sqlite3.connect(ledger)) as db, db:
            db.executescript("CREATE TABLE settings(id INTEGER,initial_cash TEXT);"
                             "CREATE TABLE predictions(created_at TEXT);CREATE TABLE events(kind TEXT,created_at TEXT);")
            db.execute("INSERT INTO settings VALUES(1,'30000')")
            db.execute("INSERT INTO predictions VALUES('2026-11-18T20:00:00Z')")
            db.execute("INSERT INTO events VALUES('open','2026-11-18T20:00:00Z')")
            db.execute("INSERT INTO events VALUES('close','2026-11-20T20:00:00Z')")
        before = hashlib.sha256(ledger.read_bytes()).digest()
        result = self.report(ledger_path=ledger)["virtual_ledger"]
        self.assertEqual(result["initial_virtual_cash"], '30000')
        self.assertEqual((result["prediction_records"], result["opened_positions"], result["closed_positions"]), (1, 1, 0))
        self.assertEqual(before, hashlib.sha256(ledger.read_bytes()).digest())

    def test_archived_cases_are_not_counted_as_completed_ai_comparisons(self):
        experiments = self.root / "forward-experiments.sqlite3"
        with closing(sqlite3.connect(experiments)) as db, db:
            db.executescript("CREATE TABLE cases(id TEXT,captured_at TEXT);"
                             "CREATE TABLE events(case_id TEXT,event_key TEXT,recorded_at TEXT,data TEXT);")
            db.execute("INSERT INTO cases VALUES('case1','2026-11-18T18:00:00Z')")
            db.execute("INSERT INTO events VALUES('case1','admission','2026-11-18T18:00:01Z',?)",
                       (json.dumps({"status": "optional_budget", "reason": "optional_capacity_reserved"}),))
            db.execute("INSERT INTO events VALUES('case1','pair_completed','2026-11-20T18:00:01Z','{}')")
        coverage = self.report(experiments_path=experiments)["forward_ai_comparison"]
        self.assertEqual(coverage["archived_cases"], 1)
        self.assertEqual(coverage["admission_statuses"], {"optional_budget": 1})
        self.assertEqual(coverage["completed_pairs"], 0)
        self.assertEqual(coverage["recorded_arm_starts"], 0)


if __name__ == "__main__":
    unittest.main()
