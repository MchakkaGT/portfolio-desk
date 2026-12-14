"""Forecasts remain measurable even when the analyst declines a paper trade."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from robinhood_review.job_workflows import FORECAST_CONTRACT, MARKET_ASSESSMENT, public_analysis
from robinhood_review.market import observed_quote
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_pipeline import (RunJournal, _capture_forecast_inputs,
                                             _choose, assessment_forecast_values)
from robinhood_review.paper_policy import BROAD_POLICY


def estimate(**changes):
    return {"ticker": "ABC", "strategy": "pass", "reason": "weak_signal",
            "rationale": "Positive demand is offset by event and valuation uncertainty.",
            "thesis": "Demand persists.", "alternative": "Wait for a less expensive entry.",
            "invalidation": "Orders contract.", "direction": "up", "expected_underlying_pct": 1.5,
            "confidence": .55, "probability_up": .55,
            "expected_return_range_pct": {"low": -4, "high": 6, "coverage": .8},
            "probability_basis": "Coarse judgment from the supplied completed indicators and company evidence.",
            "uncertainty": "Uncalibrated subjective estimates; event timing may dominate the technical setup.",
            "evidence_basis": ["The supplied completed daily trend is positive; relative strength is mixed."],
            "forecast_unavailable_reason": "", **changes}


class AssessmentForecastTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat("2026-11-23T15:30:05-05:00")
        self.row = {"sources": ["sp500"], "trade_kind": "market", "allowed_strategies": ["shares", "pass"],
                    "window": {"exit_after": "2026-11-27T10:30:00-05:00"},
                    "forecast_reference": {"price": "100.00", "as_of": self.now.isoformat(),
                                           "bid": "99.99", "ask": "100.01", "session": "regular"}}

    def choose(self, choice, *, row=None):
        run = Mock()
        with patch("robinhood_review.paper_pipeline.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: self.now.astimezone(zone)
            entries = _choose(run, {"ABC": self.row if row is None else row},
                              {"decisions": [choice], "forecast_contract": FORECAST_CONTRACT}, [], None, set())
        self.assertEqual(entries, [])
        return run.record.call_args.kwargs, run.record.call_args.args

    def test_pass_preserves_full_forecast_without_authorizing_an_entry(self):
        details, args = self.choose(estimate())
        self.assertEqual(args[3:5], ("rejected", "weak_signal"))
        self.assertEqual(details["forecast"]["probability_up"], .55)
        self.assertEqual(details["forecast"]["expected_return_range_pct"], {"low": -4, "high": 6, "coverage": .8})
        self.assertEqual(details["evidence"]["forecast_status"], "recorded")
        self.assertEqual(details["horizon_at"], self.row["window"]["exit_after"])
        self.assertEqual(details["reference_price"], "100.00")

    def test_completed_response_without_estimates_is_a_contract_failure_not_an_investment_pass(self):
        details, args = self.choose(estimate(direction=None, expected_underlying_pct=None, confidence=None,
                                             probability_up=None, expected_return_range_pct=None))
        self.assertEqual(args[3:5], ("unavailable", "forecast_contract_incomplete"))
        self.assertEqual(details["category"], "validation")
        self.assertEqual(details["evidence"]["model_reason"], "weak_signal")
        self.assertNotIn("forecast", details)

    def test_missing_quote_is_explicitly_unavailable_without_a_fabricated_forecast(self):
        row = {**self.row, "forecast_reference": None}
        details, args = self.choose(estimate(forecast_unavailable_reason="No fresh two-sided quote was supplied."), row=row)
        self.assertEqual(args[3:5], ("unavailable", "forecast_reference_unavailable"))
        self.assertEqual(details["category"], "missing_data")
        self.assertNotIn("forecast", details)

    def test_invalid_forecast_preserves_exact_failure_and_bounded_returned_fields(self):
        choice = estimate(probability_up=float("nan"), probability_basis="Quoted \\\"\n" * 500,
                          evidence_basis=["Evidence \U0001f4c8" * 500] * 12)
        details, args = self.choose(choice)
        self.assertEqual(args[4], "forecast_contract_incomplete")
        self.assertEqual(details["evidence"]["forecast_validation_error"],
                         "Forecast interval or category probabilities are inconsistent.")
        requested = details["evidence"]["forecast_requested"]
        self.assertEqual(requested["probability_up"], "nan")
        self.assertEqual(requested["expected_return_range_pct"]["low"], "-4")
        self.assertEqual(len(requested["evidence_basis"]), 8)
        self.assertLess(len(json.dumps(requested, ensure_ascii=False).encode("utf-8")), 5000)
        json.dumps(requested, allow_nan=False)
        self.assertNotIn("forecast", details)
        with self.assertRaises(ValueError):
            assessment_forecast_values(estimate(direction={"invalid": "type"}))

    def test_future_or_stale_reference_and_expired_horizon_cannot_be_scored(self):
        for offset in (-500, 1):
            row = deepcopy(self.row)
            row["forecast_reference"]["as_of"] = (self.now + timedelta(seconds=offset)).isoformat()
            _, args = self.choose(estimate(), row=row)
            self.assertEqual(args[4], "forecast_reference_unavailable")
        row = {**self.row, "window": {"exit_after": (self.now - timedelta(seconds=1)).isoformat()}}
        _, args = self.choose(estimate(), row=row)
        self.assertEqual(args[4], "forecast_reference_unavailable")

    def test_numeric_contract_rejects_false_precision_inputs_and_inconsistent_probabilities(self):
        bad = [
            {"expected_underlying_pct": float("nan")}, {"confidence": True}, {"probability_up": True},
            {"probability_up": .7}, {"direction": "down"}, {"uncertainty": ""}, {"evidence_basis": []},
            {"expected_return_range_pct": {"low": 2, "high": 6, "coverage": .8}},
            {"expected_return_range_pct": {"low": -4, "high": float("inf"), "coverage": .8}},
            {"expected_return_range_pct": {"low": -4, "high": 6, "coverage": 1}},
            {"direction": "down", "expected_underlying_pct": -1, "confidence": .8, "probability_up": .3},
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                assessment_forecast_values(estimate(**change))

    def test_forecast_direction_and_action_are_separate_and_legacy_records_still_parse(self):
        down = assessment_forecast_values(estimate(direction="down", expected_underlying_pct=-1,
                                                   confidence=.5, probability_up=.3))
        self.assertEqual((down["direction"], down["probability_up"]), ("down", .3))
        legacy = {"direction": "up", "expected_underlying_pct": 1, "confidence": .6}
        self.assertEqual(assessment_forecast_values(legacy, require_complete=False),
                         {"direction": "up", "expected_return_pct": 1, "confidence": .6})
        with self.assertRaises(ValueError):
            assessment_forecast_values(legacy)

    def test_displayed_quotes_preserve_spreads_and_provider_times_not_executable_fills(self):
        rows = {"ABC": {}}
        quote = {"symbol": "ABC", "state": "active", "bid_price": "99.95", "ask_price": "100.05",
                 "venue_bid_time": self.now.isoformat(), "venue_ask_time": self.now.isoformat()}
        client = Mock()
        client.call.return_value = {"results": [{"quote": quote}]}
        with patch("robinhood_review.paper_pipeline.require_fresh_quote", side_effect=lambda value: value):
            _capture_forecast_inputs(rows, client)
        saved = rows["ABC"]["forecast_reference"]
        self.assertEqual((saved["bid"], saved["ask"], saved["price"]), ("99.95", "100.05", "100.00"))
        self.assertEqual(saved["bid_as_of"], quote["venue_bid_time"])
        self.assertEqual(saved["price_basis"], "displayed_bid_ask_midpoint")
        self.assertEqual(saved["session"], "regular")

    def test_extended_forecast_retains_both_validated_side_times(self):
        now = self.now.replace(hour=18)
        bid_time = now - timedelta(seconds=3)
        ask_time = now - timedelta(seconds=1)
        source = {"symbol": "SPY", "state": "active", "has_traded": True,
                  "bid_price": "99.95", "ask_price": "100.05",
                  "venue_bid_time": bid_time.isoformat(), "venue_ask_time": ask_time.isoformat(),
                  "last_non_reg_trade_price": "100", "venue_last_non_reg_trade_time": now.isoformat()}
        client = Mock()
        client.call.return_value = {"results": [{"quote": source}]}
        quote = observed_quote(client, {"kind": "stock", "symbol": "SPY"}, allow_extended=True, now=now)
        rows = {"SPY": {}}
        with patch("robinhood_review.paper_pipeline.fresh_quote", return_value=quote):
            benchmark = _capture_forecast_inputs(rows, client, extended=True)
        saved = rows["SPY"]["forecast_reference"]
        self.assertEqual(saved, benchmark)
        self.assertEqual(saved["session"], "after_hours")
        self.assertEqual(datetime.fromisoformat(saved["bid_as_of"]), bid_time)
        self.assertEqual(datetime.fromisoformat(saved["ask_as_of"]), ask_time)
        self.assertEqual(datetime.fromisoformat(saved["as_of"]), bid_time)

    def test_real_worker_schema_and_result_require_the_new_forecast_contract(self):
        required = set(MARKET_ASSESSMENT["required"])
        self.assertTrue({"expected_return_range_pct", "probability_up", "probability_basis", "uncertainty",
                         "evidence_basis", "forecast_unavailable_reason"} <= required)
        response = SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({"summary": "Completed.", "briefs": [],
                                                                              "decisions": [estimate()]}))
        with patch("robinhood_review.job_workflows.subprocess.run", return_value=response) as execute, \
                patch("robinhood_review.job_workflows.codex_executable", return_value="codex-test"):
            result = public_analysis("paper", ["ABC"], {"policy": BROAD_POLICY})
        self.assertEqual(result["forecast_contract"], FORECAST_CONTRACT)
        self.assertIn("including strategy pass", execute.call_args.args[0][-1])
        self.assertEqual(execute.call_count, 1)

    def test_pass_forecast_survives_restart_and_duplicate_delivery_without_rewriting(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "paper-decisions.sqlite3"
            journal = DecisionJournal(path, clock=lambda: self.now)
            run = RunJournal(journal, {"id": "paper-forecast-fixture", "attempt": 1})
            with patch("robinhood_review.paper_pipeline.datetime", wraps=datetime) as clock:
                clock.now.side_effect = lambda zone: self.now.astimezone(zone)
                for expected in (1.5, 2):
                    entries = _choose(run, {"ABC": self.row},
                                      {"decisions": [estimate(expected_underlying_pct=expected)],
                                       "forecast_contract": FORECAST_CONTRACT}, [], None, set())
                    self.assertEqual(entries, [])
            saved = DecisionJournal(path, clock=lambda: self.now).for_job("paper-forecast-fixture", stage="analyst")
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["disposition"], "rejected")
            self.assertEqual(saved[0]["forecast"]["expected_return_pct"], "1.5")
            self.assertEqual(saved[0]["forecast"]["probability_up"], "0.55")
            self.assertEqual(saved[0]["forecast"]["expected_return_range_pct"]["coverage"], "0.8")
            self.assertIn("forecast", saved[0]["horizons"])
            self.assertFalse((Path(folder) / "paper.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
