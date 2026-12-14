import unittest
from datetime import datetime, timedelta, timezone

from robinhood_review.quant import (
    earnings_history,
    earnings_move_comparison,
    european_option_value,
    normalize_daily_bars,
    technical_analysis,
    validate_candidate,
)


class TechnicalAnalysisTests(unittest.TestCase):
    def test_known_trend_and_as_of_cutoff(self):
        start = datetime(2026, 1, 1, 21, tzinfo=timezone.utc)
        bars = [
            {"timestamp": start + timedelta(days=i), "open": 100+i,
             "high": 101+i, "low": 99+i, "close": 100+i, "volume": 1000+i}
            for i in range(42)
        ]
        bars[5]["interpolated"] = True
        result = technical_analysis(reversed(bars), as_of=bars[-2]["timestamp"])
        self.assertEqual(result["bar_count"], 40)
        self.assertEqual(result["skipped_future"], 1)
        self.assertEqual(result["skipped_interpolated"], 1)
        self.assertEqual(result["last_close"], 140)
        self.assertEqual(result["sma"]["20"], 130.5)
        self.assertIsNone(result["sma"]["50"])
        self.assertEqual(result["rsi_14"], 100)
        self.assertEqual(result["prior_20_bar_range"], {"support": 119, "resistance": 140})
        self.assertIsNotNone(result["macd"]["signal"])

    def test_daily_bar_cannot_leak_before_session_close(self):
        bars = [{"begins_at": "2026-11-12T00:00:00Z", "session": "reg",
                 "open_price": "100", "high_price": "105", "low_price": "99",
                 "close_price": "102", "volume": 100}]
        before = technical_analysis(normalize_daily_bars(bars), as_of="2026-11-12T20:59:59Z")
        after = technical_analysis(normalize_daily_bars(bars), as_of="2026-11-12T21:00:00Z")
        self.assertEqual(before["bar_count"], 0)
        self.assertEqual(after["last_close"], 102)

    def test_earnings_price_pair_requires_causal_order(self):
        event = {"release_at": "2026-11-12T21:15:00Z", "eps_estimate": "-1",
                 "eps_actual": "-0.5", "pre_close": "100", "pre_close_at": "2026-11-12T21:00:00Z",
                 "post_close": "107", "post_close_at": "2026-11-13T21:00:00Z"}
        before = earnings_history([event], as_of="2026-11-13T20:00:00Z")
        after = earnings_history([event], as_of="2026-11-13T21:00:00Z")
        self.assertEqual(before["sample_size"], 0)
        self.assertEqual(after["events"][0]["eps_surprise_pct"], 50)
        self.assertEqual(after["median_absolute_move_pct"], 7)
        comparison = earnings_move_comparison(after, {"implied_straddle_move_proxy_pct": 5})
        self.assertEqual(comparison["implied_minus_historical_median_pp"], -2)
        self.assertEqual(comparison["historical_moves_exceeding_implied"], 1)


class StrategyValidationTests(unittest.TestCase):
    def candidate(self):
        quote = {"bid": "99.90", "ask": "100.10", "bid_size": 20,
                 "ask_size": 20, "timestamp": "2026-11-12T19:59:45Z"}
        return {
            "symbol": "TEST", "strategy": "shares", "quantity": 10,
            "as_of": "2026-11-12T20:00:00Z", "exit_at": "2026-11-13T20:00:00Z",
            "spot": {"price": 100, "timestamp": quote["timestamp"]}, "equity_quote": quote,
            "fee_per_unit": 0.02, "slippage_bps": 5, "cash_available": 10000,
            "portfolio_value": 100000, "existing_symbol_exposure": 0,
            "max_loss": 1050, "max_concentration_pct": 2, "scenario_source": "Hypothesis",
            "technical": {"last_bar_at": "2026-11-11T21:00:00Z",
                          "signals": {"rsi_vs_50": "bullish", "close_vs_sma20": "bullish"}},
            "scenarios": [{"move_pct": -4, "weight": .25}, {"move_pct": 4, "weight": .75}],
        }

    def test_bid_ask_and_fees_apply_to_both_sides(self):
        result = validate_candidate(self.candidate())
        self.assertTrue(result["can_paper_trade"])
        self.assertAlmostEqual(result["entry_cost"], 1001.7005)
        self.assertAlmostEqual(result["scenario_expected_pnl"], 16.59)
        self.assertEqual(result["scenario_probability_of_profit"], .75)
        self.assertEqual(result["reason_details"], [])
        self.assertEqual(validate_candidate({"strategy": "pass"})["reason_details"], [])

    def test_blocks_stale_quote_and_exposure_breach(self):
        candidate = self.candidate()
        candidate["equity_quote"]["timestamp"] = "2026-11-12T19:00:00Z"
        result = validate_candidate(candidate)
        self.assertFalse(result["can_paper_trade"])
        self.assertIn("stale", result["reasons"][0].lower())
        detail = result["reason_details"][0]
        self.assertEqual((detail["code"], detail["category"]), ("quote_age", "liquidity"))
        self.assertEqual(detail["observed"]["age_seconds"], 3600)
        self.assertEqual(detail["threshold"], {"min_age_seconds": 0, "max_age_seconds": 120})
        candidate = self.candidate()
        candidate["existing_symbol_exposure"] = 1500
        result = validate_candidate(candidate)
        self.assertFalse(result["can_paper_trade"])
        self.assertTrue(any("concentration" in reason for reason in result["reasons"]))

    def test_liquidity_details_report_displayed_depth_and_configured_spread(self):
        candidate = self.candidate()
        candidate["equity_quote"]["ask_size"] = 3
        detail = validate_candidate(candidate)["reason_details"][0]
        self.assertEqual(detail["code"], "quote_depth")
        self.assertEqual(detail["observed"], {"field": "equity_quote", "bid_size": 20, "ask_size": 3})
        self.assertEqual(detail["threshold"], {"min_bid_size": 10, "min_ask_size": 10})

        candidate["equity_quote"].update(ask_size=20, bid="98", ask="102")
        candidate["max_spread_pct"] = 0.75
        detail = validate_candidate(candidate)["reason_details"][0]
        self.assertEqual(detail["code"], "quote_spread")
        self.assertEqual(detail["observed"]["spread_pct"], 4)
        self.assertEqual(detail["threshold"], {"max_spread_pct": 0.75})

    def test_risk_and_technical_details_follow_legacy_reason_order(self):
        candidate = self.candidate()
        candidate.update(cash_available=950, max_loss=1000, existing_symbol_exposure=1500,
                         technical={"last_bar_at": "2026-11-04T20:00:00Z",
                                    "signals": {"rsi_vs_50": "bearish", "close_vs_sma20": "bearish"}})
        result = validate_candidate(candidate)
        details = result["reason_details"]
        self.assertEqual([row["message"] for row in details], result["reasons"])
        self.assertEqual([row["code"] for row in details], [
            "insufficient_cash", "maximum_loss", "symbol_concentration", "opposing_technicals", "technical_age",
        ])
        self.assertAlmostEqual(details[0]["observed"]["entry_cost_usd"], 1001.7005)
        self.assertEqual(details[0]["threshold"], {"available_cash_usd": 950})
        self.assertAlmostEqual(details[1]["observed"]["modeled_loss_usd"], 1001.9005)
        self.assertEqual(details[1]["threshold"], {"max_loss_usd": 1000})
        self.assertAlmostEqual(details[2]["observed"]["proposed_concentration_pct"], 2.5017005)
        self.assertEqual(details[2]["threshold"], {"max_concentration_pct": 2})
        self.assertEqual(details[3]["observed"]["supporting_count"], 0)
        self.assertEqual(details[3]["threshold"], {"min_supporting_count": 1, "applies_at_directional_count": 2})
        self.assertEqual(details[4]["observed"]["age_seconds"], 691200)
        self.assertEqual(details[4]["threshold"], {"min_age_seconds": 0, "max_age_seconds": 604800})

    def test_invalid_inputs_and_scenario_weights_record_actual_values(self):
        candidate = self.candidate()
        candidate["quantity"] = "unknown quantity"
        detail = validate_candidate(candidate)["reason_details"][0]
        self.assertEqual(detail["code"], "invalid_number")
        self.assertEqual(detail["observed"], {"field": "quantity", "value": "unknown quantity"})
        self.assertEqual(detail["threshold"], {"expected": "finite number"})

        candidate = self.candidate()
        candidate["scenarios"][1]["weight"] = 0.55
        detail = validate_candidate(candidate)["reason_details"][0]
        self.assertEqual(detail["code"], "scenario_weights_sum")
        self.assertEqual(detail["observed"], {"total_weight": 0.8})
        self.assertEqual(detail["threshold"], {"required_total_weight": 1, "tolerance": 1e-8})

    def test_correct_stock_direction_can_lose_after_iv_crush(self):
        candidate = self.candidate()
        candidate.update({"strategy": "call", "quantity": 1,
                          "legs": [{"kind": "call", "strike": 100, "multiplier": 100, "implied_volatility": 1,
                                    "expires_at": "2026-11-20T21:00:00Z", "bid": "7.9", "ask": "8.1",
                                    "bid_size": 5, "ask_size": 5, "timestamp": "2026-11-12T19:59:45Z"}],
                          "scenarios": [{"move_pct": -4, "weight": .25, "iv_multiplier": .25},
                                        {"move_pct": 4, "weight": .75, "iv_multiplier": .25}]})
        result = validate_candidate(candidate)
        self.assertLess(result["scenarios"][1]["pnl"], 0)
        self.assertLess(result["scenarios"][1]["pnl_change_from_iv_assumption"], 0)
        self.assertAlmostEqual(result["expiration_breakevens"]["upper"], 108.10445)
        self.assertFalse(result["can_paper_trade"])
        detail = next(row for row in result["reason_details"] if row["code"] == "nonpositive_expected_return")
        self.assertAlmostEqual(detail["observed"]["expected_pnl_usd"], result["scenario_expected_pnl"])
        self.assertEqual(detail["threshold"], {"expected_pnl_usd_above": 0})
        self.assertAlmostEqual(european_option_value("call", 100, 100, 1, .2, .05), 10.45058, places=5)


if __name__ == "__main__":
    unittest.main()
