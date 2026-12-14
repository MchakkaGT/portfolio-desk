import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from robinhood_review.background import main
from robinhood_review import bull_bear
from robinhood_review.forward_experiments import ExperimentStore, arm_input, capture, run_comparison
from robinhood_review.job_workflows import WorkflowError, run_workflow
from robinhood_review.jobs import JobQueue, LostLease
from robinhood_review.paper_decisions import DecisionJournal


class ForwardExperimentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.now = datetime.fromisoformat("2026-11-19T14:00:00-05:00")
        self.queue = JobQueue(self.directory / "automation.sqlite3", clock=lambda: self.now)
        self.queue.initialize()
        with self.queue._write() as db:
            self.queue._enqueue(db, "paper", self.now)
        self.source = self.queue.running(self.queue.claim({"paper"}))
        self.queue.reserve_analysis(self.source)
        self.check = lambda: self.queue.check(self.source)
        self.reference = {"price": "100", "as_of": self.now.isoformat(), "source": "fixture"}
        self.benchmark = {"price": "500", "as_of": self.now.isoformat(), "source": "fixture"}
        self.input = {"ticker": "XYZ", "allowed_strategies": ["shares", "pass"],
                      "forecast_horizon": "2026-11-24T10:30:00-05:00", "forecast_reference": self.reference,
                      "technicals": {"rsi": 55}, "fundamentals": {"pe": 20},
                      "investment_evidence": {"version": "quant-evidence-v1", "signal": {"samples": 22}},
                      "company_news": [{"title": "Dated development", "summary": "Reported orders improved.",
                                        "sources": [{"role": "primary", "url": "https://issuer.example/report",
                                                     "finding": "Issuer reported order figures.", "published_on": "2026-11-19"},
                                                    {"role": "independent", "url": "https://coverage.example/report",
                                                     "finding": "Demand improved with margin risk.", "published_on": "2026-11-19"}]}]}

    def capture(self, row=None):
        return capture(self.queue, self.source, self.directory, [row or self.input], now=self.now,
                       check=self.check, benchmark=self.benchmark)

    def comparison(self):
        receipt = self.capture()
        self.assertEqual(receipt["cases"][0]["status"], "queued")
        return self.queue.running(self.queue.claim({"paper_compare"})), receipt["cases"][0]["case_id"]

    def analyze(self, context, **kwargs):
        self.now += timedelta(seconds=1)
        enhanced = "investment_evidence" in context["input"]
        return {"ticker": "XYZ", "strategy": "shares" if enhanced else "pass", "reason": "setup_supported" if enhanced else "weak_signal",
                "rationale": "Evidence weighed.", "thesis": "Orders improve.", "alternative": "Cash.",
                "invalidation": "Orders decline.", "direction": "up" if enhanced else "down",
                "expected_underlying_pct": 3 if enhanced else -2, "confidence": .7 if enhanced else .8,
                "expected_return_range_pct": {"low": -8, "high": 8, "coverage": .8},
                "probability_up": .7 if enhanced else .1, "probability_basis": "Uncalibrated judgment from reported orders.",
                "uncertainty": "Margins and the broad market could overwhelm the order signal.",
                "evidence_basis": ["Frozen issuer orders and independent margin-risk finding."],
                "forecast_unavailable_reason": ""}

    def test_capture_is_immutable_and_arms_differ_only_in_quantitative_field(self):
        receipt = self.capture()
        case_id = receipt["cases"][0]["case_id"]
        store = ExperimentStore(self.directory)
        packet = store.case(case_id)
        baseline, enhanced = arm_input(packet, "baseline"), arm_input(packet, "enhanced")
        removed = enhanced["input"].pop("investment_evidence")
        self.assertEqual(baseline, enhanced)
        self.assertEqual(removed, self.input["investment_evidence"])
        self.input["company_news"][0]["summary"] = "Changed later."
        self.assertEqual(store.case(case_id)["input"]["company_news"][0]["summary"], "Reported orders improved.")
        with closing(sqlite3.connect(store.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE cases SET ticker='NEW'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT OR REPLACE INTO cases SELECT * FROM cases")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT OR REPLACE INTO events SELECT * FROM events")

    def test_complete_source_findings_are_preserved_and_private_fields_are_rejected(self):
        self.input["company_news"][0]["summary"] = "a" * 4000
        self.input["company_news"][0]["sources"][0]["finding"] = "b" * 3000
        receipt = self.capture()
        packet = ExperimentStore(self.directory).case(receipt["cases"][0]["case_id"])
        self.assertEqual(packet["input"]["company_news"], self.input["company_news"])
        self.input["account_number"] = "private"
        with self.assertRaisesRegex(ValueError, "public fields"):
            self.capture()

    def test_shadow_can_share_prior_validated_earnings_without_changing_live_input(self):
        row = json.loads(json.dumps(self.input))
        row["company_news"] = []
        prior = {**self.input["company_news"][0], "ticker": "XYZ", "kind": "earnings",
                 "date": "2026-11-19", "saved_at": (self.now - timedelta(minutes=10)).isoformat(),
                 "event_date": "2026-11-24"}
        result = capture(self.queue, self.source, self.directory, [row], now=self.now,
                         check=self.check, benchmark=self.benchmark, existing_briefs=[prior])
        self.assertEqual(result["cases"][0]["status"], "queued")
        packet = ExperimentStore(self.directory).case(result["cases"][0]["case_id"])
        self.assertEqual(packet["shadow_prior_brief_count"], 1)
        self.assertEqual(packet["input"]["company_news"][0]["kind"], "earnings")
        self.assertEqual(packet["input"]["company_news"][0]["saved_at"], prior["saved_at"])
        self.assertEqual(row["company_news"], [])
        baseline, enhanced = arm_input(packet, "baseline"), arm_input(packet, "enhanced")
        enhanced["input"].pop("investment_evidence")
        self.assertEqual(baseline, enhanced)

    def test_shadow_never_reads_post_capture_revisions_future_sources_or_same_publisher(self):
        row = json.loads(json.dumps(self.input))
        row["company_news"] = []
        prior = {**self.input["company_news"][0], "ticker": "XYZ", "kind": "thesis",
                 "date": "2026-11-19", "saved_at": (self.now - timedelta(minutes=10)).isoformat()}
        for edit in (lambda brief: brief.update(saved_at=(self.now + timedelta(seconds=1)).isoformat()),
                     lambda brief: brief["sources"][0].update(published_on="2026-11-20"),
                     lambda brief: brief["sources"][1].update(url="https://www.issuer.example/coverage")):
            brief = json.loads(json.dumps(prior))
            edit(brief)
            result = capture(self.queue, self.source, self.directory, [row], now=self.now,
                             check=self.check, benchmark=self.benchmark, existing_briefs=[brief])
            packet = ExperimentStore(self.directory).case(result["cases"][0]["case_id"])
            self.assertEqual(packet["shadow_prior_brief_count"], 0)
            self.assertEqual(result["cases"][0]["reason"], "frozen_primary_and_independent_findings_missing")
        self.assertIsNone(self.queue.claim({"paper_compare"}))

    def test_complete_pair_uses_two_reserved_starts_without_broker_or_ledger(self):
        job, case_id = self.comparison()
        with patch("robinhood_review.forward_experiments.closed_book_analysis", side_effect=AssertionError):
            result = run_comparison(self.queue, job, self.directory, analyze=self.analyze, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "completed")
        self.assertFalse((self.directory / "paper.sqlite3").exists())
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 3)
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 2)
        records = DecisionJournal(self.directory / "paper-decisions.sqlite3").for_job(job["id"])
        self.assertEqual({row["evidence"]["arm"] for row in records}, {"baseline", "enhanced"})
        self.assertTrue(all(row["reference"]["price"] == "100" for row in records))
        again = run_comparison(self.queue, job, self.directory, analyze=lambda *_: self.fail("Duplicate model start"), clock=lambda: self.now)
        self.assertEqual(again["comparison"], "pair_already_reserved")
        report = ExperimentStore(self.directory).report()
        self.assertEqual(report["coverage"]["completed_pairs"], 1)
        self.assertEqual(report["coverage"]["matched_observed_pairs"], 0)
        self.assertIsNone(report["prediction_accuracy"]["enhanced"]["direction_accuracy"])
        self.assertEqual(report["trading_profitability"]["status"], "not_simulated")

    def test_bull_bear_uses_identical_full_inputs_and_preserves_both_decisions_and_usage(self):
        self.input["trade_kind"] = "market"
        receipt = capture(self.queue, self.source, self.directory, [self.input], now=self.now,
                          check=self.check, benchmark=self.benchmark, protocol=bull_bear.VERSION)
        self.assertEqual(receipt["version"], bull_bear.VERSION)
        case = receipt["cases"][0]
        self.assertEqual(case["status"], "queued")
        store = ExperimentStore(self.directory)
        packet = store.case(case["case_id"])
        self.assertEqual(arm_input(packet, "baseline"), arm_input(packet, "enhanced"))
        self.assertEqual(packet["baseline"], bull_bear.JUDGMENT_VERSION)
        self.assertNotEqual(packet["arm_prompt_sha256"]["baseline"], packet["arm_prompt_sha256"]["enhanced"])
        inputs = {}

        def analyze(context, *, arm, timeout):
            inputs[arm] = (context, timeout)
            result = self.analyze(context)
            result.update(strategy="pass" if arm == "baseline" else "shares",
                          allocation=None if arm == "baseline" else {
                              "cash_pct": 10, "rationale": "Small relative to available cash.", "downside": "Orders may miss."},
                          trade_assessment={"decisive_factor": "supported_setup",
                                            "net_edge_rationale": "A small increase covers costs.",
                                            "downside_and_mitigation": "Reduce exposure given uncertainty.",
                                            "smaller_position_vs_cash": "Cash avoids a gap.",
                                            "reconsider_when": "Watch orders."})
            return result, {"status": "completed", "elapsed_seconds": 1.5, "tokens": {"output_tokens": 900}}

        job = self.queue.running(self.queue.claim({"paper_compare"}))
        result = run_comparison(self.queue, job, self.directory, analyze=analyze, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "completed")
        self.assertEqual(inputs["baseline"], inputs["enhanced"])
        report = store.report(protocol=bull_bear.VERSION)
        self.assertEqual(report["coverage"]["completed_forecast_pairs"], 1)
        self.assertEqual(report["decisions"]["completed_pair_counts"], {"pass/shares": 1})
        self.assertEqual(report["trading_profitability"]["coverage"]["supplied_records"], 1)
        self.assertEqual(report["model_usage"]["enhanced"]["tokens"]["output_tokens"], 900)
        self.assertEqual(report["cases"][0]["arms"]["baseline"]["output"]["strategy"], "pass")
        self.assertEqual(report["cases"][0]["arms"]["enhanced"]["output"]["strategy"], "shares")
        self.assertEqual(store.report()["coverage"]["archived_cases"], 0)
        self.assertFalse((self.directory / "paper.sqlite3").exists())
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 2)

    def test_bull_bear_excludes_earnings_from_the_shared_share_replay(self):
        self.input.update(trade_kind="earnings", allowed_strategies=["call", "put", "shares", "pass"])
        receipt = capture(self.queue, self.source, self.directory, [self.input], now=self.now,
                          check=self.check, benchmark=self.benchmark, protocol=bull_bear.VERSION)
        self.assertEqual(receipt["cases"][0]["reason"], "outside_regular_share_study")
        self.assertIsNone(self.queue.claim({"paper_compare"}))

    def test_completed_pass_without_quantitative_forecast_is_a_recorded_contract_failure(self):
        job, _ = self.comparison()

        def no_forecast(context, **kwargs):
            output = self.analyze(context)
            output.update(strategy="pass", direction=None, expected_underlying_pct=None, confidence=None)
            return output

        result = run_comparison(self.queue, job, self.directory, analyze=no_forecast, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "completed")
        self.assertTrue(all(arm["status"] == "forecast_contract_violation" for arm in result["forecasts"].values()))
        rows = DecisionJournal(self.directory / "paper-decisions.sqlite3").for_job(job["id"])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["disposition"] == "unavailable" and row["forecast"] is None for row in rows))
        report = ExperimentStore(self.directory).report()
        self.assertEqual(report["coverage"]["completed_pairs"], 1)
        self.assertEqual(report["coverage"]["completed_forecast_pairs"], 0)
        self.assertEqual(report["coverage"]["completed_unscorable_pairs"], 1)
        self.assertEqual(report["coverage"]["matched_observed_pairs"], 0)
        self.assertEqual(report["coverage"]["recorded_launch_attempts"], 2)

    def test_case_eligibility_records_missing_sources_stale_quotes_and_future_publication(self):
        for reason, edit in (("frozen_primary_and_independent_findings_missing", lambda row: row.update(company_news=[])),
                             ("fresh_common_reference_unavailable", lambda row: row.update(forecast_reference={**self.reference, "as_of": (self.now - timedelta(minutes=3)).isoformat()})),
                             ("future_or_invalid_publication_material", lambda row: row["company_news"][0]["sources"][1].update(published_on="2026-11-20"))):
            row = json.loads(json.dumps(self.input))
            edit(row)
            receipt = self.capture(row)
            self.assertEqual(receipt["cases"][0]["reason"], reason)
        self.assertEqual(len(ExperimentStore(self.directory).records()), 3)
        self.assertIsNone(self.queue.claim({"paper_compare"}))

    def test_admission_report_distinguishes_missing_inputs_from_budget_deferral_and_execution(self):
        missing = json.loads(json.dumps(self.input))
        missing["company_news"] = []
        self.capture(missing)
        self.queue.research_limits["optional"] = 1
        self.capture()
        report = ExperimentStore(self.directory).report()
        diagnostics = report["admission_diagnostics"]
        self.assertEqual(diagnostics["status_counts"], {"ineligible": 1, "optional_budget": 1})
        self.assertEqual(diagnostics["eligibility_reason_counts"],
                         {"frozen_primary_and_independent_findings_missing": 1})
        self.assertEqual(diagnostics["execution_status"], "no_pair_was_queued")
        dates = diagnostics["capture_timestamps_by_status"]["optional_budget"]
        self.assertEqual(datetime.fromisoformat(dates["first_at"]), self.now)
        self.assertEqual(dates["first_at"], dates["last_at"])
        self.assertFalse(diagnostics["automatic_stale_replay"])
        self.assertEqual(report["coverage"]["recorded_launch_attempts"], 0)
        self.assertEqual(report["coverage"]["budget_deferred_cases"], 1)
        self.assertEqual(report["prediction_accuracy"]["enhanced"]["sample_size"], 0)

    def test_any_future_source_or_brief_publication_blocks_the_entire_archived_case(self):
        future = {"role": "independent", "url": "https://future.example/report", "finding": "Future earnings result.",
                  "published_on": "2026-11-20"}
        self.input["company_news"][0]["sources"].append(future)
        receipt = self.capture()
        item = receipt["cases"][0]
        self.assertEqual(item["reason"], "future_or_invalid_publication_material")
        self.assertEqual(ExperimentStore(self.directory).case(item["case_id"])["input"]["company_news"][0]["sources"][-1], future)
        self.assertIsNone(self.queue.claim({"paper_compare"}))
        self.input["company_news"][0]["sources"].pop()
        self.input["company_news"][0]["saved_at"] = (self.now + timedelta(seconds=1)).isoformat()
        self.assertEqual(self.capture()["cases"][0]["reason"], "future_or_invalid_publication_material")

    def test_announced_future_catalyst_date_is_not_a_future_publication(self):
        self.input["company_news"][0]["event_date"] = "2026-11-24"
        self.assertEqual(self.capture()["cases"][0]["status"], "queued")

    def test_budget_reserves_both_or_neither_and_rechecks_before_launch(self):
        job, _ = self.comparison()
        self.queue.research_limits["optional"] = 1
        result = run_comparison(self.queue, job, self.directory, analyze=lambda *_: self.fail("No budget"), clock=lambda: self.now)
        self.assertEqual(result["comparison"], "optional_budget")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["used"], 1)
        with self.queue._write() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM comparison_start_reservations").fetchone()[0], 0)

    def test_duplicate_pair_reservations_are_atomic(self):
        job, _ = self.comparison()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.queue.reserve_comparison(job), range(2)))
        self.assertEqual(sum(result["allowed"] for result in results), 1)
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 2)

    def test_crash_recovery_and_manual_retry_cannot_spend_pair_again(self):
        job, _ = self.comparison()
        self.assertTrue(self.queue.reserve_comparison(job)["allowed"])
        self.queue.fail(job, "Worker crashed", retry=True)
        self.assertIsNone(self.queue.claim({"paper_compare"}))
        with self.assertRaisesRegex(ValueError, "cannot be retried"):
            self.queue.retry_failed(job["id"])
        restarted = JobQueue(self.queue.path, clock=lambda: self.now)
        self.assertEqual(restarted.diagnostics()["research_budget"]["optional_used"], 2)

    def test_one_pair_per_date_and_comparison_does_not_occupy_paper_lane(self):
        job, _ = self.comparison()
        self.assertIsNotNone(job)
        other = json.loads(json.dumps(self.input))
        other["ticker"] = "ABC"
        receipt = self.capture(other)
        self.assertEqual(receipt["cases"][0]["status"], "daily_pair_limit")
        # Original paper workflow is still running alongside this independent lane.
        self.queue.check(self.source)

    def test_comparison_cannot_consume_the_live_event_sources_optional_start(self):
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET workflow='paper_event' WHERE id=?", (self.source["id"],))
        self.source["workflow"] = "paper_event"
        receipt = self.capture()
        self.assertEqual(receipt["cases"][0]["status"], "source_event_priority")
        self.assertIsNone(self.queue.claim({"paper_compare"}))
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 0)

    def pending_event(self, *, expired=False):
        with self.queue._write() as db:
            event_id = self.queue._enqueue(db, "paper_event", self.now,
                                           expires=self.now + timedelta(minutes=-1 if expired else 10))
            db.execute("INSERT INTO paper_event_triggers VALUES(?,?,?,?,?,?)",
                       (event_id, "OTHER", self.now.date().isoformat(), "unusual_volume", self.now.isoformat(), "{}"))
        return event_id

    def test_unrelated_waiting_live_event_keeps_priority_at_offer_and_reservation(self):
        event_id = self.pending_event()
        # Existing live Paper Lab owns the lane, so this viable event is waiting.
        self.assertIsNone(self.queue.claim({"paper_event"}))
        receipt = self.capture()
        self.assertEqual(receipt["cases"][0]["status"], "live_event_priority")
        self.assertEqual(receipt["cases"][0]["live_job_id"], event_id)
        self.assertIsNone(self.queue.claim({"paper_compare"}))

    def test_live_event_arriving_after_pair_admission_prevents_two_start_reservation(self):
        job, _ = self.comparison()
        self.pending_event()
        result = run_comparison(self.queue, job, self.directory, analyze=lambda *_: self.fail("Live event has priority"), clock=lambda: self.now)
        self.assertEqual(result["comparison"], "live_event_priority")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 0)

    def test_expired_live_event_does_not_block_a_fresh_comparison(self):
        self.pending_event(expired=True)
        self.assertEqual(self.capture()["cases"][0]["status"], "queued")

    def test_partial_pair_keeps_first_output_and_does_not_retry_model_failure(self):
        job, _ = self.comparison()
        calls = []

        def partial(context, **kwargs):
            calls.append(context)
            if len(calls) == 2:
                raise WorkflowError("Provider unavailable", retryable=True)
            return self.analyze(context)

        result = run_comparison(self.queue, job, self.directory, analyze=partial, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "incomplete")
        self.assertEqual(len(calls), 2)
        report = ExperimentStore(self.directory).report()
        self.assertEqual(report["coverage"]["incomplete_pairs"], 1)
        self.assertEqual(report["coverage"]["matched_observed_pairs"], 0)
        self.assertEqual(report["coverage"]["recorded_launch_attempts"], 2)

    def test_actual_matched_outcomes_score_accuracy_magnitude_and_calibration_only(self):
        job, _ = self.comparison()
        run_comparison(self.queue, job, self.directory, analyze=self.analyze, clock=lambda: self.now)
        self.now = datetime.fromisoformat("2026-11-24T10:30:10-05:00")
        journal = DecisionJournal(self.directory / "paper-decisions.sqlite3", clock=lambda: self.now)
        for row in journal.for_job(job["id"]):
            journal.observe(row["id"], "forecast", start=None, end={"price": "104", "as_of": "2026-11-24T10:30:00-05:00"},
                            benchmark_end={"price": "505", "as_of": "2026-11-24T10:30:00-05:00"})
        report = ExperimentStore(self.directory).report()
        self.assertEqual(report["coverage"]["matched_observed_pairs"], 1)
        self.assertEqual(report["prediction_accuracy"]["baseline"]["direction_accuracy"], 0)
        self.assertEqual(report["prediction_accuracy"]["enhanced"]["direction_accuracy"], 1)
        self.assertAlmostEqual(report["prediction_accuracy"]["enhanced"]["mean_absolute_magnitude_error_pp"], 1)
        self.assertAlmostEqual(report["prediction_accuracy"]["enhanced"]["calibration"]["brier_score"], .09)
        self.assertAlmostEqual(report["prediction_accuracy"]["baseline"]["up_probability_brier"], .81)
        self.assertAlmostEqual(report["prediction_accuracy"]["enhanced"]["up_probability_brier"], .09)
        self.assertEqual(report["prediction_accuracy"]["enhanced"]["return_interval_coverage"], 1)
        self.assertEqual(report["prediction_accuracy"]["enhanced"]["mean_return_interval_score_pp"], 16)
        self.assertEqual(report["risk_adjusted_performance"]["status"], "not_simulated")
        self.assertEqual(journal.summary()["metrics"]["direction_sample_size"], 0)
        self.assertEqual(journal.summary()["experimental_forecast_assessments"], 2)
        self.assertEqual(journal.evaluation_records(), [])
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--data-dir", str(self.directory), "forward-experiments"])
        self.assertEqual(json.loads(output.getvalue())["coverage"]["matched_observed_pairs"], 1)

    def test_expired_case_does_not_launch_or_reserve(self):
        job, _ = self.comparison()
        # Keep an owned lease long enough to test the experiment's independent TTL check.
        self.now += timedelta(minutes=16)
        with self.assertRaises(LostLease):
            run_comparison(self.queue, job, self.directory, analyze=self.analyze, clock=lambda: self.now)
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 0)

    def test_delayed_pair_never_spends_budget_if_both_forecasts_cannot_stay_fresh(self):
        job, _ = self.comparison()
        self.now += timedelta(minutes=4)
        result = run_comparison(self.queue, job, self.directory, analyze=lambda *_: self.fail("Stale pair must not launch"), clock=lambda: self.now)
        self.assertEqual(result["comparison"], "insufficient_time_for_two_fresh_forecasts")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 0)

    def test_first_arm_delay_cannot_launch_a_second_stale_arm(self):
        job, _ = self.comparison()
        calls = []

        def delayed(context, **kwargs):
            calls.append(context)
            self.now += timedelta(seconds=430)
            return self.analyze(context)

        result = run_comparison(self.queue, job, self.directory, analyze=delayed, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "incomplete")
        self.assertEqual(len(calls), 1)
        report = ExperimentStore(self.directory).report()
        complete = [arm for arm in report["cases"][0]["arms"].values() if arm["output"]]
        self.assertEqual(complete[0]["forecast_record"]["status"], "unscorable_reference_or_horizon")
        self.assertEqual(report["coverage"]["matched_observed_pairs"], 0)

    def test_usage_limit_in_pair_records_partial_and_sets_existing_shared_backoff(self):
        from robinhood_review.job_workflows import RESEARCH_USAGE_LIMIT

        job, _ = self.comparison()

        def limited(*_, **kwargs):
            raise WorkflowError(RESEARCH_USAGE_LIMIT)

        result = run_comparison(self.queue, job, self.directory, analyze=limited, clock=lambda: self.now)
        self.assertEqual(result["comparison"], "incomplete")
        self.assertEqual(self.queue.diagnostics()["research_budget"]["scheduled"]["status"], "usage_backoff")

    def test_comparison_workflow_never_initializes_a_broker(self):
        job, _ = self.comparison()
        with patch("robinhood_review.forward_experiments.run_comparison", return_value={"persisted": True}) as run:
            result = run_workflow(self.queue, job, self.directory, connect=lambda *_: self.fail("Broker must not initialize"))
        self.assertTrue(result["persisted"])
        run.assert_called_once()

    def test_comparison_rejects_aliased_journal_before_spending_model_budget(self):
        job, _ = self.comparison()
        unrelated = self.directory / "unrelated.sqlite3"
        unrelated.write_bytes(b"Unrelated private fixture")
        os.link(unrelated, self.directory / "paper-decisions.sqlite3")
        with self.assertRaises(ValueError):
            run_comparison(self.queue, job, self.directory,
                           analyze=lambda *_args, **_kwargs: self.fail("Unsafe journal must not reach a model"),
                           clock=lambda: self.now)
        self.assertEqual(self.queue.diagnostics()["research_budget"]["optional_used"], 0)
        self.assertEqual(unrelated.read_bytes(), b"Unrelated private fixture")
        with self.assertRaises(ValueError):
            ExperimentStore(self.directory).report()


if __name__ == "__main__":
    unittest.main()
