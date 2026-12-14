import math
import unittest
from datetime import date, datetime, time, timedelta

from robinhood_review.market_sessions import EASTERN, regular_close
from robinhood_review.portfolio_risk import portfolio_context, validate_context


class PortfolioRiskTests(unittest.TestCase):
    def setUp(self):
        self.as_of = datetime(2026, 11, 18, 10, 30, tzinfo=EASTERN)
        day = date(2026, 11, 17)
        days = []
        while len(days) < 100:
            if regular_close(day):
                days.append(day)
            day -= timedelta(days=1)
        self.days = list(reversed(days))
        returns = [.012, -.009, .004, -.003, .008, -.006, .002]
        price = 100
        self.history = []
        for index, day in enumerate(self.days):
            price *= 1 + returns[index % len(returns)]
            self.history.append({"date": day.isoformat(), "close": price})
        self.position = {"instrument": {"kind": "stock", "symbol": "AAA"},
                         "market_value": "500.00", "entry_cost": "480.00"}

    def context(self, **overrides):
        inputs = {"histories": {"AAA": self.history, "BBB": self.history},
                  "positions": [self.position], "equity": "30000", "candidate": "BBB",
                  "candidate_sector": "Technology", "sectors": {"AAA": "Technology"},
                  "candidate_debit": "500", "as_of": self.as_of}
        return portfolio_context(**{**inputs, **overrides})

    def test_matched_correlation_and_cash_weighted_risk(self):
        result = self.context()
        pair, = result["correlations"]
        self.assertEqual(pair["samples"], 99)
        self.assertEqual(pair["raw_correlation"], 1)
        self.assertEqual(pair["shrunk_correlation"], .8)
        self.assertEqual(pair["downside_cooccurrence_fraction"], 1)
        self.assertEqual(result["before"]["cvar_tail_samples"], 5)
        self.assertGreater(result["after"]["daily_volatility_pct"], result["before"]["daily_volatility_pct"])
        self.assertLess(result["after"]["daily_volatility_pct"], .1)
        self.assertAlmostEqual(result["exposure"]["after_sector_weights_pct"]["Technology"], 1000 / 30000 * 100, places=5)
        self.assertEqual(result["mode"], "shadow")
        self.assertIn("high_candidate_correlation", [warning["code"] for warning in result["warnings"]])

    def test_uninvested_cash_is_zero_and_candidate_risk_scales_with_debit(self):
        small = self.context(positions=[], candidate_debit=250)
        large = self.context(positions=[], candidate_debit=500)
        self.assertEqual(small["before"]["daily_volatility_pct"], 0)
        self.assertEqual(small["before"]["historical_cvar_95_loss_pct"], 0)
        self.assertAlmostEqual(large["after"]["daily_volatility_pct"],
                               small["after"]["daily_volatility_pct"] * 2, places=5)

    def test_future_closes_cannot_change_current_risk_and_missing_days_do_not_bridge(self):
        future = {"date": "2026-11-18", "close": 1000000}
        baseline = self.context()
        changed = self.context(histories={"AAA": [*self.history, future], "BBB": [*self.history, future]})
        self.assertEqual(baseline, changed)
        incomplete = self.history.copy()
        incomplete.pop(40)
        result = self.context(histories={"AAA": incomplete, "BBB": self.history})
        self.assertEqual(result["correlations"][0]["samples"], 97)

    def test_stale_and_small_samples_are_unknown(self):
        result = self.context(histories={"AAA": self.history[:-1], "BBB": self.history})
        self.assertIsNone(result["before"]["daily_volatility_pct"])
        self.assertIsNone(result["correlations"][0]["raw_correlation"])
        self.assertIn("risk_history_unavailable", [warning["code"] for warning in result["warnings"]])
        short = self.context(histories={"AAA": self.history[-45:], "BBB": self.history[-45:]})
        self.assertIsNotNone(short["after"]["daily_volatility_pct"])
        self.assertIsNone(short["after"]["historical_cvar_95_loss_pct"])
        self.assertIn("insufficient_tail_samples", [warning["code"] for warning in short["warnings"]])

    def test_option_risk_is_not_replaced_by_underlying_returns(self):
        option = {**self.position, "instrument": {"kind": "option", "symbol": "AAA"}, "market_value": "200"}
        result = self.context(positions=[option])
        self.assertIsNone(result["before"]["daily_volatility_pct"])
        self.assertIsNone(result["after"]["historical_cvar_95_loss_pct"])
        self.assertEqual(result["exposure"]["option_premium_symbols"], ["AAA"])
        self.assertIn("option_delta_unmodeled", [warning["code"] for warning in result["warnings"]])

    def test_cost_proxy_and_changed_positions_are_descriptive_warnings(self):
        proxy = {**self.position, "market_value": None}
        result = self.context(positions=[proxy])
        self.assertEqual(result["exposure"]["basis"], "entry_cost_proxy")
        self.assertIn("entry_cost_proxy", [warning["code"] for warning in result["warnings"]])
        unchanged = validate_context(result, [proxy], "30000", "500")
        changed = validate_context(result, [self.position], "30000", "500")
        self.assertFalse(unchanged["would_block"])
        self.assertEqual(changed["reasons"], [])
        self.assertIn("portfolio_context_changed", [warning["code"] for warning in changed["warnings"]])

    def test_conflicting_and_nonfinite_prices_never_create_correlations(self):
        bad = [*self.history, {"date": self.history[-1]["date"], "close": math.inf}]
        self.assertEqual(self.context(histories={"AAA": bad, "BBB": self.history})["correlations"][0]["samples"], 99)
        bad[-1] = {**self.history[-1], "close": 9}
        result = self.context(histories={"AAA": bad, "BBB": self.history})
        self.assertFalse(result["correlations"][0]["fresh"])
        self.assertIsNone(result["correlations"][0]["raw_correlation"])


if __name__ == "__main__":
    unittest.main()
