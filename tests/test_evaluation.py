import unittest

from robinhood_review.evaluation import chronological_split, paper_evidence, strategy_evidence


def stamp(day):
    return f"2026-11-{day:02d}T16:00:00-05:00"


def record(id, predicted, outcome, *, published=None):
    return {"id": id, "features_as_of": stamp(predicted), "prediction_at": stamp(predicted),
            "outcome_at": stamp(outcome), "label_available_at": stamp(published or outcome)}


class EvaluationTests(unittest.TestCase):
    def test_split_purges_unavailable_labels_and_orders_each_window(self):
        data = [record("late-test", 22, 23), record("test", 18, 19), record("train-late", 4, 7, published=10),
                record("train2", 3, 4), record("train1", 1, 2), record("validation", 10, 14),
                record("validation-late", 16, 18), record("test-late", 20, 21)]
        result = chronological_split(data, validation_start=stamp(10), test_start=stamp(18), test_end=stamp(21))
        self.assertEqual([r["id"] for r in result["train"]], ["train1", "train2"])
        self.assertEqual([r["id"] for r in result["validation"]], ["validation"])
        self.assertEqual([r["id"] for r in result["test"]], ["test"])
        self.assertEqual({r["id"]: r["reason"] for r in result["excluded"]}, {
            "train-late": "label_crosses_boundary", "validation-late": "label_crosses_boundary",
            "test-late": "label_crosses_boundary", "late-test": "outside_test_period",
        })

    def test_split_rejects_lookahead_and_ambiguous_timestamps(self):
        row = record("a", 1, 3)
        split = {"validation_start": stamp(10), "test_start": stamp(18)}
        with self.assertRaisesRegex(ValueError, "features_as_of <= prediction_at"):
            chronological_split([{**row, "features_as_of": stamp(2)}], **split)
        with self.assertRaisesRegex(ValueError, "include a time zone"):
            chronological_split([{**row, "features_as_of": "2026-11-01T15:00:00"}], **split)

    def test_evidence_keeps_outcome_coverage_and_benchmarks_separate(self):
        common = {"mode": "forward_paper", "prediction_at": stamp(1), "strategy": "earnings"}
        data = [
            {**common, "id": 1, "outcome_available_at": stamp(3), "direction_correct": True,
             "confidence": "0.8", "return_pct": "-6", "benchmark_return_pct": "2", "expected_return_pct": "4"},
            {**common, "id": 2, "outcome_available_at": stamp(4), "direction_correct": False,
             "confidence": 1, "return_pct": "10"},
            {**common, "id": 3},
            {"id": 4, "mode": "backtest", "return_pct": 100},
        ]
        result = strategy_evidence(data)
        summary = result["overall"]
        self.assertEqual(result["excluded_non_forward_count"], 1)
        self.assertEqual((summary["prediction_count"], summary["completed_trade_count"]), (3, 2))
        self.assertEqual(summary["direction_accuracy"], 0.5)
        self.assertEqual(summary["direction_correct_count"], 1)
        low, high = summary["direction_accuracy_interval_95"]
        self.assertAlmostEqual(low, 0.0945312, places=6)
        self.assertAlmostEqual(high, 0.9054688, places=6)
        self.assertEqual(summary["mean_return_pct"], 2)
        self.assertEqual(summary["benchmark_pair_count"], 1)
        self.assertEqual(summary["mean_active_return_pct"], -8)
        self.assertEqual(summary["mean_absolute_forecast_error_pct"], 10)
        self.assertAlmostEqual(summary["calibration"]["brier_score"], 0.52)
        self.assertEqual(summary["calibration"]["bins"][0]["count"], 2)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            strategy_evidence([data[0], data[0]])

    def test_paper_summary_uses_first_scored_observation_and_includes_pass(self):
        data = {
            "predictions": [
                {"id": 1, "created_at": stamp(1), "symbol": "ABC", "strategy": "call",
                 "expected_return_pct": 5, "expected_underlying_return_pct": 4,
                 "confidence": 0.7, "model_version": "v1", "judgment_version": "paper-judgment-v1",
                 "horizon_days": 1, "observations": [
                     {"recorded_at": stamp(2), "direction_correct": False, "underlying_return_pct": -3},
                     {"recorded_at": stamp(3), "direction_correct": True, "underlying_return_pct": 4},
                 ]},
                {"id": 2, "created_at": stamp(1), "symbol": "ABC", "strategy": "pass", "horizon_days": 2, "observations": [
                    {"observed_at": stamp(2), "direction_correct": True},
                ]},
            ],
            "trade_history": [{"prediction_id": 1, "return_pct": -8, "benchmark_return_pct": 1, "closed_at": stamp(2)}],
        }
        result = paper_evidence(data)
        self.assertEqual(result["overall"]["prediction_count"], 2)
        self.assertEqual(result["overall"]["completed_trade_count"], 1)
        self.assertEqual(result["overall"]["direction_accuracy"], 0.5)
        self.assertEqual(result["overall"]["underlying_forecast_pair_count"], 1)
        self.assertEqual(result["overall"]["mean_absolute_move_magnitude_error_pct"], 1)
        self.assertEqual(result["overall"]["mean_absolute_underlying_forecast_error_pct"], 7)
        self.assertEqual(result["by_ticker"][0]["group"], "ABC")
        self.assertEqual(result["by_strategy"][1]["completed_trade_count"], 0)
        self.assertEqual(result["by_strategy"][0]["direction_accuracy"], 0)
        self.assertEqual([group["group"] for group in result["by_horizon_days"]], ["1", "2"])
        self.assertEqual({group["group"] for group in result["by_judgment_version"]},
                         {"paper-judgment-v1", "Unspecified"})

    def test_trading_uses_closed_net_amounts_and_keeps_missing_results_unknown(self):
        trades = [{"prediction_id": idx, "realized_pnl": pnl} for idx, pnl in enumerate(("10", "20", "-5", "0"))]
        complete = paper_evidence({"trade_history": trades})["trading"]
        self.assertEqual(complete["realized_net_pnl"], 25)
        self.assertEqual(complete["average_win"], 15)
        self.assertEqual(complete["average_loss"], -5)
        self.assertEqual(complete["flat_trade_count"], 1)
        self.assertEqual(complete["win_fraction"], 0.5)
        partial = paper_evidence({"trade_history": [*trades, {"prediction_id": 4}]})["trading"]
        self.assertEqual((partial["net_pnl_sample_count"], partial["closed_trade_count"]), (4, 5))
        self.assertIsNone(partial["realized_net_pnl"])

    def test_portfolio_prefers_current_equity_and_groups_latest_eastern_day_marks(self):
        data = {
            "initial_cash": 100, "equity": 105, "max_drawdown_pct": "9.09",
            "equity_history": [
                {"created_at": stamp(14), "equity": "110"},
                {"created_at": "2026-11-12T15:30:00-05:00", "equity": 101},
                {"created_at": "2026-11-13T02:30:00+00:00", "equity": 100},
                {"created_at": stamp(16), "equity": 100},
            ],
            "benchmark": {"symbol": "SPY", "samples": 3, "start": stamp(12), "end": stamp(16),
                          "price_return_pct": "-2.00", "portfolio_return_pct": "1.00", "active_return_pct": "3.00"},
            "open_positions": [
                {"instrument": {"symbol": "ABC", "kind": "stock"}, "market_value": 15},
                {"instrument": {"symbol": "ABC", "kind": "option"}, "market_value": 10},
                {"instrument": {"symbol": "DEF", "kind": "stock"}, "market_value": 20},
            ],
        }
        portfolio = paper_evidence(data)["portfolio"]
        risk = portfolio["risk"]
        self.assertEqual(portfolio["valuation_source"], "current")
        self.assertEqual(portfolio["net_pnl"], 5)
        self.assertAlmostEqual(portfolio["net_total_return_pct"], 5)
        self.assertEqual(risk["max_drawdown_pct"], 9.09)
        self.assertEqual((risk["equity_snapshot_count"], risk["sampled_day_count"], risk["return_sample_count"]), (4, 3, 2))
        self.assertAlmostEqual(risk["sampled_period_volatility_pct"], 13.4993113, places=5)
        self.assertEqual(risk["concentration"]["largest_symbol"], "ABC")
        self.assertAlmostEqual(risk["concentration"]["largest_symbol_weight_pct"], 25 / 105 * 100)
        self.assertEqual(portfolio["matched_benchmark"]["cash_return_pct"], 0)
        self.assertEqual(portfolio["matched_benchmark"]["active_return_vs_cash_pct"], 1)

    def test_stale_equity_falls_back_to_dated_snapshot_without_inventing_risk(self):
        portfolio = paper_evidence({
            "initial_cash": 100, "equity": None,
            "equity_history": [{"created_at": stamp(13), "equity": 98}],
            "open_positions": [{"instrument": {"symbol": "ABC"}, "market_value": None}],
        })["portfolio"]
        self.assertEqual(portfolio["valuation_source"], "saved_snapshot")
        self.assertEqual(portfolio["valuation_at"], "2026-11-13T21:00:00+00:00")
        self.assertAlmostEqual(portfolio["net_total_return_pct"], -2)
        self.assertIsNone(portfolio["risk"]["sampled_period_volatility_pct"])
        self.assertIsNone(portfolio["risk"]["concentration"]["largest_symbol_weight_pct"])
        self.assertIsNone(portfolio["matched_benchmark"]["cash_return_pct"])
