import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from robinhood_review.decision_policy import decision_economics, quote_costs
from robinhood_review.quant import validate_candidate


class DecisionCostTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 16, tzinfo=timezone.utc)
        self.reference = {"bid": "99.90", "ask": "100.10", "as_of": self.now.isoformat(), "session": "regular"}

    def test_descriptive_share_costs_match_actual_validator_scenarios(self):
        diagnostic = decision_economics({"strategy": "pass", "expected_underlying_pct": .5}, self.reference)
        quote = {**self.reference, "timestamp": self.reference["as_of"], "bid_size": 100, "ask_size": 100}
        report = validate_candidate({
            "symbol": "XYZ", "strategy": "shares", "as_of": self.now.isoformat(),
            "exit_at": (self.now + timedelta(days=3)).isoformat(), "quantity": 2,
            "fee_per_unit": 0, "slippage_bps": 5, "cash_available": 30000, "portfolio_value": 30000,
            "existing_symbol_exposure": 0, "max_loss": 3000, "concentration_warning_pct": 2,
            "equity_quote": quote, "spot": {"price": 100, "timestamp": self.now.isoformat()},
            "technical": {"last_bar_at": (self.now - timedelta(days=1)).isoformat(),
                          "signals": {"trend": "bullish", "momentum": "bullish"}},
            "scenario_source": "Synthetic symmetric sensitivity",
            "scenarios": [{"move_pct": -1, "weight": .25}, {"move_pct": 1, "weight": .75}],
        })
        self.assertTrue(report["can_paper_trade"], report)
        self.assertAlmostEqual(float(diagnostic["indicative_net_share_return_pct"]),
                               report["scenario_expected_return_pct"], places=6)
        self.assertTrue(diagnostic["pass_with_positive_net_share_forecast"])
        self.assertFalse(diagnostic["authorizes_entry"])

    def test_costs_can_exceed_a_positive_forecast_and_extended_slippage_is_higher(self):
        weak = decision_economics({"strategy": "pass", "expected_underlying_pct": .1}, self.reference)
        self.assertLess(Decimal(weak["indicative_net_share_return_pct"]), 0)
        self.assertFalse(weak["pass_with_positive_net_share_forecast"])
        regular = quote_costs(self.reference)
        extended = quote_costs({**self.reference, "session": "after_hours"})
        self.assertGreater(Decimal(extended["share_round_trip_cost_pct"]), Decimal(regular["share_round_trip_cost_pct"]))

    def test_missing_invalid_or_nonfinite_prices_never_manufacture_economics(self):
        for reference in (None, {}, {**self.reference, "bid": "NaN"}, {**self.reference, "ask": 0},
                          {**self.reference, "bid": 101}, {"bid": 99, "ask": 100}):
            with self.subTest(reference=reference):
                self.assertEqual(quote_costs(reference)["status"], "unavailable")
        result = decision_economics({"strategy": "pass", "expected_underlying_pct": "NaN"}, self.reference)
        self.assertEqual(result["forecast_status"], "unavailable")
        self.assertNotIn("indicative_net_share_return_pct", result)
