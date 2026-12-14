import copy
from datetime import datetime, timedelta
import io
import json
import unittest
from unittest.mock import patch

from robinhood_review.paired_evaluation import compare, main


def stamp(day, hour=16):
    return f"2026-11-{day:02d}T{hour:02d}:00:00-05:00"


def decision(action="buy", direction="up", expected=5, confidence=.6):
    return {"status": "evaluated", "action": action, "direction": direction,
            "expected_return_pct": expected, "confidence": confidence}


def opportunity(identity="one", *, ticker="AAA", day=2, entry=100, exit_price=105,
                baseline=None, enhanced=None, batch=None):
    return {"id": identity, "ticker": ticker, "prediction_at": stamp(day),
            "features_as_of": stamp(day), "reference_price": 100, "horizon_sessions": 3,
            "batch_id": batch or f"batch-{day}", "benchmark_reference_price": 400,
            "arms": {"baseline": baseline or decision(), "enhanced": enhanced or decision()},
            "outcome": {"entry_at": stamp(day + 1, 9), "exit_at": stamp(day + 4, 9),
                        "label_available_at": stamp(day + 4), "entry_open": entry, "exit_open": exit_price,
                        "benchmark_entry_open": 400, "benchmark_exit_open": 404,
                        "daily_marks": []}}


OPTIONS = {"as_of": stamp(30, 23), "validation_start": stamp(10), "test_start": stamp(18),
           "bootstrap_samples": 100}


def evaluate(rows, **kwargs):
    return compare(rows, **{**OPTIONS, **kwargs})


def book(report, arm="baseline", *, cohort="train", scope="paired_complete_analysis"):
    return report["cohorts"][cohort]["simulations"][scope]["books"][arm]


class PairedEvaluationTests(unittest.TestCase):
    def test_hypothetical_cash10_is_opt_in_shared_and_based_on_remaining_cash(self):
        rows = [opportunity("first", ticker="AAA", day=2), opportunity("second", ticker="BBB", day=3)]
        report = evaluate(rows, allocation_cash_pct=10, slippage_bps=0, half_spread_bps=0)
        self.assertNotIn("max_debit", report["execution"])
        self.assertNotIn("max_symbol_pct", report["execution"])
        for arm in ("baseline", "enhanced", "always_buy"):
            trades = book(report, arm)["trades"]
            self.assertEqual([trade["quantity"] for trade in trades], [30, 27])
            self.assertEqual([trade["debit"] for trade in trades], [3000, 2700])
        self.assertEqual(book(report, "cash")["net_pnl"], 0)
        self.assertEqual(evaluate(rows), evaluate(rows, allocation_cash_pct=None))
        self.assertNotEqual(evaluate(rows)["protocol_sha256"], report["protocol_sha256"])
        with self.assertRaisesRegex(ValueError, "predeclared"):
            evaluate(rows, allocation_cash_pct=20)

    def test_hypothetical_cash10_retains_execution_guards_and_costs(self):
        row = opportunity(entry=102)
        report = evaluate([row], allocation_cash_pct=10)
        for arm in ("baseline", "enhanced", "always_buy"):
            self.assertEqual(book(report, arm)["blocked_counts"], {"forecast_price_drift": 1})
        rows = [opportunity("a", ticker="AAA", batch="same"), opportunity("b", ticker="BBB", batch="same")]
        report = evaluate(rows, allocation_cash_pct=10)
        self.assertEqual(book(report)["completed_trade_count"], 1)
        self.assertEqual(book(report)["blocked_counts"], {"per_batch_attempt_limit": 1})
        flat = evaluate([opportunity(exit_price=100)], allocation_cash_pct=10)
        self.assertLess(book(flat)["net_pnl"], 0)
        self.assertIsNotNone(book(flat)["trades"][0]["matched_notional_spy_net_pnl"])
        rows = [opportunity(symbol, ticker=symbol, batch=symbol) for symbol in ("AAA", "BBB", "CCC", "DDD")]
        limited = evaluate(rows, allocation_cash_pct=10)
        self.assertEqual(book(limited)["completed_trade_count"], 3)
        self.assertEqual(book(limited)["blocked_counts"], {"maximum_positions": 1})

    def test_forecast_anchor_and_trade_fill_returns_are_separate(self):
        row = opportunity(entry=100.5, exit_price=105,
                          enhanced=decision("pass", "down", -10, .8))
        report = evaluate([row], half_spread_bps=0, slippage_bps=0)
        baseline = report["cohorts"]["train"]["prediction"]["baseline"]
        self.assertEqual(baseline["direction_accuracy"], 1)
        self.assertAlmostEqual(baseline["mean_absolute_underlying_forecast_error_pct"], 0)
        self.assertAlmostEqual(baseline["calibration"]["brier_score"], .16)
        self.assertGreater(book(report)["net_pnl"], 0)
        self.assertNotAlmostEqual(book(report)["trades"][0]["net_return_pct"], 5)
        self.assertEqual(book(report, "enhanced")["completed_trade_count"], 0)
        self.assertEqual(book(report)["trades"][0]["quantity"], 4)
        differences = report["cohorts"]["train"]["paired_differences_enhanced_minus_baseline"]
        self.assertAlmostEqual(differences["absolute_move_magnitude_error_pp"]["mean_difference"], 5)
        self.assertAlmostEqual(differences["absolute_signed_return_error_pp"]["mean_difference"], 15)

    def test_identical_arms_have_identical_books_and_costs_lose_on_flat_price(self):
        report = evaluate([opportunity(exit_price=100)])
        self.assertEqual(book(report), book(report, "enhanced"))
        self.assertLess(book(report)["net_pnl"], 0)
        trade = book(report)["trades"][0]
        self.assertLessEqual(trade["debit"], 500)
        self.assertAlmostEqual(trade["entry_price"], 100 * 1.001 * 1.0005)
        self.assertAlmostEqual(trade["exit_price"], 100 * .999 * .9995)
        self.assertEqual(book(report, "cash")["net_pnl"], 0)

    def test_missing_research_is_not_an_investment_pass_or_a_paired_quality_result(self):
        row = opportunity(baseline={"status": "unavailable", "reason": "usage_limit"})
        report = evaluate([row])
        self.assertEqual(report["coverage"]["arms"]["baseline"], {"unavailable": 1})
        self.assertEqual(report["cohorts"]["train"]["paired_complete_analysis"], 0)
        self.assertEqual(book(report, "enhanced")["completed_trade_count"], 0)
        scope = "operational_with_missing_analysis_cash"
        self.assertEqual(book(report, scope=scope)["net_pnl"], 0)
        self.assertGreater(book(report, "enhanced", scope=scope)["net_pnl"], 0)

    def test_chronological_boundaries_purge_unavailable_labels(self):
        rows = [opportunity("train"), opportunity("late-training", day=6),
                opportunity("validation", day=10), opportunity("test", day=18)]
        report = evaluate(rows)
        self.assertEqual(report["cohorts"]["train"]["opportunities_with_known_outcomes"], 1)
        self.assertEqual(report["cohorts"]["validation"]["opportunities_with_known_outcomes"], 1)
        self.assertEqual(report["cohorts"]["test"]["opportunities_with_known_outcomes"], 1)
        self.assertEqual(report["chronology"]["excluded"], [{"id": "late-training", "reason": "label_crosses_boundary"}])

    def test_future_labels_are_pending_before_future_price_values_are_read(self):
        row = opportunity()
        row["outcome"].update(label_available_at="2026-12-04T16:00:00-05:00", entry_open="future price")
        report = evaluate([row])
        self.assertEqual(report["coverage"]["pending_or_missing_outcomes"], 1)
        self.assertEqual(report["coverage"]["known_outcomes"], 0)
        self.assertEqual(book(report)["completed_trade_count"], 0)

    def test_two_candidates_share_one_entry_attempt_in_the_same_batch(self):
        rows = [opportunity("aaa", ticker="AAA", baseline=decision("pass")),
                opportunity("bbb", ticker="BBB")]
        report = evaluate(rows)
        self.assertEqual(book(report)["trades"][0]["ticker"], "BBB")
        self.assertEqual(book(report, "enhanced")["trades"][0]["ticker"], "AAA")
        self.assertEqual(book(report, "enhanced")["blocked_counts"], {"per_batch_attempt_limit": 1})
        self.assertEqual(book(report, "enhanced")["entry_attempts"], 1)

    def test_position_limit_and_exact_same_time_exit_releases_capacity(self):
        rows = []
        for i in range(4):
            row = opportunity(str(i), ticker=f"AAA{i}", batch=f"distinct-{i}")
            rows.append(row)
        report = evaluate(rows)
        self.assertEqual(book(report)["completed_trade_count"], 3)
        self.assertEqual(book(report)["blocked_counts"], {"maximum_positions": 1})
        self.assertLessEqual(book(report)["maximum_observed_invested_pct"], 5.1)

        following = opportunity("after-exit", day=5, batch="later")
        following["outcome"].update(entry_open=105, benchmark_entry_open=404, exit_open=110,
                                    benchmark_exit_open=408)
        following["reference_price"] = 105
        # This row enters at exactly the first opportunity's exit instant.
        report = evaluate([opportunity(), following], validation_start=stamp(15), test_start=stamp(22))
        self.assertEqual(book(report)["completed_trade_count"], 2)
        self.assertEqual(book(report)["blocked_counts"], {})

    def test_symbol_duplicates_and_one_share_capital_limit_are_explicit(self):
        row = opportunity("same", batch="separate")
        report = evaluate([opportunity(), row])
        self.assertEqual(book(report)["blocked_counts"], {"existing_symbol_position": 1})
        expensive = opportunity(entry=600)
        expensive["reference_price"] = 600
        report = evaluate([expensive])
        self.assertEqual(book(report)["blocked_counts"], {"insufficient_capital_for_one_share": 1})

    def test_sector_unknown_does_not_generate_a_fake_extra_gate(self):
        row = opportunity()
        row["sector"] = None
        report = evaluate([row])
        self.assertEqual(book(report)["completed_trade_count"], 1)

    def test_calibration_is_unknown_when_no_probability_was_declared(self):
        row = opportunity(baseline=decision(confidence=None), enhanced=decision(confidence=None))
        report = evaluate([row])
        for arm in ("baseline", "enhanced"):
            calibration = report["cohorts"]["train"]["prediction"][arm]["calibration"]
            self.assertEqual(calibration["count"], 0)
            self.assertIsNone(calibration["brier_score"])

    def test_risk_estimates_require_complete_daily_marks_and_never_infinite_sharpe(self):
        row = opportunity(entry=100, exit_price=100)
        for day in (3, 4, 5):
            row["outcome"]["daily_marks"].append({"at": stamp(day), "close": 100, "benchmark_close": 400})
        report = evaluate([row], half_spread_bps=0, slippage_bps=0)
        risk = book(report)["risk"]
        self.assertTrue(risk["daily_panel_complete"])
        self.assertEqual(risk["daily_return_samples"], 3)
        self.assertEqual(risk["daily_volatility_pct"], 0)
        self.assertIsNone(risk["annualized_sharpe_zero_cash_rate"])
        row["outcome"]["daily_marks"].pop(1)
        risk = book(evaluate([row]))["risk"]
        self.assertFalse(risk["daily_panel_complete"])
        self.assertIsNone(risk["annualized_volatility_pct"])

    def test_no_daily_path_keeps_volatility_unknown(self):
        risk = book(evaluate([opportunity()]))["risk"]
        self.assertEqual(risk["stale_daily_close_samples"], 3)
        self.assertIsNone(risk["annualized_volatility_pct"])
        self.assertIsNotNone(risk["sampled_max_drawdown_pct"])

    def test_conflicting_shared_prices_are_rejected(self):
        row = opportunity("second", ticker="BBB")
        row["outcome"]["benchmark_entry_open"] = 401
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            evaluate([opportunity(), row])

    def test_future_daily_mark_values_are_not_read(self):
        row = opportunity()
        row["outcome"]["daily_marks"].append({"at": "2026-12-01T16:00:00-05:00", "close": "future"})
        self.assertEqual(book(evaluate([row]))["completed_trade_count"], 1)

    def test_timing_duplicate_id_and_invalid_risk_parameters_fail_closed(self):
        for key, value in (("max_debit", 501), ("max_symbol_pct", 3), ("max_positions", 4),
                           ("half_spread_bps", -1), ("slippage_bps", float("inf"))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                evaluate([opportunity()], **{key: value})
        with self.assertRaisesRegex(ValueError, "unique"):
            evaluate([opportunity(), opportunity()])
        row = opportunity()
        row["features_as_of"] = stamp(3)
        with self.assertRaisesRegex(ValueError, "features_as_of"):
            evaluate([row])
        row = opportunity()
        row["outcome"]["entry_at"] = row["prediction_at"]
        with self.assertRaisesRegex(ValueError, "prediction_at <"):
            evaluate([row])

    def test_horizons_are_compared_separately(self):
        row = opportunity("five")
        row["horizon_sessions"] = 5
        with self.assertRaisesRegex(ValueError, "horizon separately"):
            evaluate([opportunity(), row])
        self.assertEqual(evaluate([row])["horizon_sessions"], 5)

    def test_paired_day_cluster_uncertainty_is_reproducible(self):
        rows = [opportunity(str(day), day=day, baseline=decision("pass")) for day in (2, 3, 4)]
        report = evaluate(rows, validation_start=stamp(15), test_start=stamp(22))
        differences = report["cohorts"]["train"]["paired_differences_enhanced_minus_baseline"]
        self.assertEqual(differences["net_pnl_usd_per_opportunity"]["decision_day_clusters"], 3)
        self.assertIsNotNone(differences["net_pnl_usd_per_opportunity"]["interval_95"])
        again = evaluate(rows, validation_start=stamp(15), test_start=stamp(22))
        self.assertEqual(report, again)
        changed = copy.deepcopy(rows)
        changed[0]["arms"]["baseline"]["confidence"] = .65
        self.assertNotEqual(report["input_sha256"], evaluate(changed)["input_sha256"])

    def test_spy_and_simple_baselines_share_the_reported_dates(self):
        report = evaluate([opportunity()])
        group = report["cohorts"]["train"]["simulations"]["paired_complete_analysis"]
        self.assertAlmostEqual(group["benchmark"]["price_return_pct"], 1)
        self.assertLess(group["benchmark"]["net_return_pct"], 1)
        self.assertIn("always_buy", group["books"])
        self.assertEqual(group["books"]["cash"]["net_return_pct"], 0)
        self.assertAlmostEqual(book(report)["active_return_vs_spy_price_pp"], book(report)["net_return_pct"] - 1)

    def test_matched_notional_spy_uses_stock_debit_and_same_costs(self):
        report = evaluate([opportunity()])
        trade = book(report)["trades"][0]
        spy_units = trade["debit"] / (400 * 1.001 * 1.0005)
        expected = spy_units * 404 * .999 * .9995 - trade["debit"]
        self.assertAlmostEqual(trade["matched_notional_spy_net_pnl"], expected)
        matched = book(report)["matched_notional_spy"]
        self.assertEqual((matched["matched_trade_count"], matched["total_trade_count"]), (1, 1))
        self.assertAlmostEqual(matched["net_pnl"], expected)
        self.assertAlmostEqual(matched["active_pnl_usd"], book(report)["net_pnl"] - expected)

    def test_missing_matched_spy_prices_remain_unknown(self):
        row = opportunity()
        row["outcome"].pop("benchmark_entry_open")
        matched = book(evaluate([row]))["matched_notional_spy"]
        self.assertEqual(matched["matched_trade_count"], 0)
        self.assertIsNone(matched["net_pnl"])
        self.assertIsNone(matched["active_pnl_usd"])

    def test_stale_portfolio_marks_do_not_become_observed_drawdown(self):
        first, second = opportunity(), opportunity("two", ticker="BBB", batch="another")
        first["outcome"]["daily_marks"] = [{"at": stamp(day), "close": 80, "benchmark_close": 400} for day in (3, 4, 5)]
        result = book(evaluate([first, second]))
        self.assertEqual(result["risk"]["stale_daily_close_samples"], 3)
        self.assertGreater(result["risk"]["stale_valuation_observations_excluded"], 0)
        self.assertIsNone(result["risk"]["annualized_volatility_pct"])
        self.assertLess(result["risk"]["sampled_max_drawdown_pct"], .02)

    def test_cost_or_split_change_changes_the_protocol_fingerprint(self):
        rows = [opportunity()]
        baseline = evaluate(rows)
        costs = evaluate(rows, half_spread_bps=20)
        split = evaluate(rows, validation_start=stamp(11))
        self.assertEqual(baseline["input_sha256"], costs["input_sha256"])
        self.assertNotEqual(baseline["protocol_sha256"], costs["protocol_sha256"])
        self.assertNotEqual(baseline["protocol_sha256"], split["protocol_sha256"])

    def test_production_reference_drift_and_target_guards_are_common_and_visible(self):
        row = opportunity(entry=101.1)
        report = evaluate([row])
        for arm in ("baseline", "enhanced", "always_buy"):
            self.assertEqual(book(report, arm)["blocked_counts"], {"forecast_price_drift": 1})
        row = opportunity(entry=100.8, baseline=decision(expected=.5), enhanced=decision(expected=.5))
        report = evaluate([row])
        for arm in ("baseline", "enhanced"):
            self.assertEqual(book(report, arm)["blocked_counts"], {"forecast_target_already_reached": 1})
        self.assertEqual(book(report, "always_buy")["completed_trade_count"], 1)

    def test_analysis_buys_need_an_actionable_up_forecast(self):
        row = opportunity(baseline=decision(direction=None, expected=None),
                          enhanced=decision(direction="flat", expected=.1))
        report = evaluate([row])
        self.assertEqual(book(report)["blocked_counts"], {"actionable_forecast_unavailable": 1})
        self.assertEqual(book(report, "enhanced")["blocked_counts"], {"forecast_direction_inconsistent": 1})

    def test_headline_prediction_metrics_use_identical_declared_cases(self):
        first = opportunity()
        second = opportunity("second", ticker="BBB", enhanced=decision("pass", None, None, None))
        report = evaluate([first, second])
        cohort = report["cohorts"]["train"]
        self.assertEqual(cohort["prediction"]["baseline"]["direction_count"], 2)
        self.assertEqual(cohort["prediction"]["enhanced"]["direction_count"], 1)
        self.assertEqual(cohort["matched_prediction"]["opportunities"], 1)
        for arm in ("baseline", "enhanced"):
            self.assertEqual(cohort["matched_prediction"][arm]["direction_count"], 1)
        first["arms"]["enhanced"]["confidence"] = None
        matched = evaluate([first])["cohorts"]["train"]["matched_prediction"]
        self.assertEqual(matched["opportunities"], 1)
        self.assertEqual(matched["calibration_common_opportunities"], 0)

    def test_cli_and_input_are_read_only(self):
        rows = [opportunity()]
        before = copy.deepcopy(rows)
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps({"opportunities": rows}))), patch("sys.stdout", output):
            code = main(["--as-of", OPTIONS["as_of"], "--validation-start", OPTIONS["validation_start"],
                         "--test-start", OPTIONS["test_start"]])
        self.assertEqual(code, 0)
        self.assertEqual(rows, before)
        self.assertEqual(json.loads(output.getvalue())["coverage"]["known_outcomes"], 1)


if __name__ == "__main__":
    unittest.main()
