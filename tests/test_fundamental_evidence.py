from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

from robinhood_review.fundamental_evidence import financial_context


NOW = datetime(2026, 11, 18, 20, tzinfo=timezone.utc)


def quarter(year, number, revenue, net, gross=None):
    endings = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}
    return {"fiscal_year": year, "fiscal_quarter": number,
            "period_end_date": f"{year}-{endings[number]}",
            "revenue": revenue, "net_income": net, "gross_profit": gross}


def current_quarters():
    return [quarter(2026, 3, "120", "24", "60"),
            quarter(2026, 2, 110, 15, 50), quarter(2026, 1, 100, 10, 45),
            quarter(2025, 4, 90, 5, 40), quarter(2025, 3, 100, 10, 40)]


def context(financials=None, fundamentals=None, ratings=None, *, as_of=NOW):
    return financial_context(financials, fundamentals, ratings, as_of=as_of)


class FinancialContextTests(unittest.TestCase):
    def test_exact_fiscal_quarter_yoy_and_margin_changes(self):
        rows = current_quarters()
        rows.append(quarter(2025, 2, 900, 800, 850))
        result = context(list(reversed(rows)))
        self.assertEqual(result["latest_period_end"], "2026-09-30")
        self.assertAlmostEqual(result["revenue_yoy_pct"], 20)
        self.assertAlmostEqual(result["net_income_yoy_pct"], 140)
        self.assertAlmostEqual(result["gross_margin_pct"], 50)
        self.assertAlmostEqual(result["gross_margin_yoy_change_pp"], 10)
        self.assertAlmostEqual(result["net_margin_pct"], 20)
        self.assertAlmostEqual(result["net_margin_yoy_change_pp"], 10)

    def test_four_consecutive_quarters_cross_year_ttm_and_valuation(self):
        result = context(current_quarters(), {"market_cap_usd": "4200"})
        self.assertEqual(result["ttm_revenue"], 420)
        self.assertEqual(result["ttm_net_income"], 54)
        self.assertEqual(result["price_to_sales"], 10)
        self.assertAlmostEqual(result["ttm_earnings_yield_pct"], 54/4200*100)
        self.assertNotIn("ttm_requires_four_consecutive_quarters", result["flags"])

    def test_four_records_with_missing_middle_quarter_cannot_form_ttm(self):
        rows = [row for row in current_quarters() if row["fiscal_quarter"] != 2]
        self.assertEqual(len(rows), 4)
        result = context(rows, {"market_cap_usd": 4200})
        for field in ("ttm_revenue", "ttm_net_income", "price_to_sales", "ttm_earnings_yield_pct"):
            self.assertIsNone(result[field])
        self.assertIn("ttm_requires_four_consecutive_quarters", result["flags"])

    def test_missing_prior_is_unknown_not_nearest_period_comparison(self):
        rows = [row for row in current_quarters() if row["fiscal_year"] != 2025 or row["fiscal_quarter"] != 3]
        result = context(rows)
        for field in ("revenue_yoy_pct", "net_income_yoy_pct", "gross_margin_yoy_change_pp", "net_margin_yoy_change_pp"):
            self.assertIsNone(result[field])
        self.assertEqual(result["ttm_revenue"], 420)

    def test_zero_negative_and_nonfinite_prior_growth_denominators_remain_unknown(self):
        for value in (0, -100, None, "not reported", "NaN", "Infinity", True):
            with self.subTest(prior=value):
                result = context([quarter(2026, 3, 120, 24, 60), quarter(2025, 3, value, value, 40)])
                self.assertIsNone(result["revenue_yoy_pct"])
                self.assertIsNone(result["net_income_yoy_pct"])

    def test_current_loss_against_positive_prior_is_measured_and_flagged(self):
        result = context([quarter(2026, 3, 100, -10, 50), quarter(2025, 3, 100, 20, 50)])
        self.assertAlmostEqual(result["net_income_yoy_pct"], -150)
        self.assertAlmostEqual(result["net_margin_pct"], -10)
        self.assertIn("latest_quarter_loss", result["flags"])

    def test_missing_metric_preserves_other_ttm_metrics_without_imputation(self):
        rows = current_quarters()
        rows[1]["net_income"] = None
        result = context(rows, {"market_cap_usd": 4200})
        self.assertEqual(result["ttm_revenue"], 420)
        self.assertEqual(result["price_to_sales"], 10)
        self.assertIsNone(result["ttm_net_income"])
        self.assertIsNone(result["ttm_earnings_yield_pct"])

    def test_future_periods_duplicates_and_invalid_quarter_labels_excluded(self):
        rows = current_quarters()
        rows += [quarter(2026, 4, 9999, 9999, 9999), deepcopy(rows[0]),
                 {**rows[0], "fiscal_year": "2026"}, {**rows[0], "fiscal_quarter": True},
                 {**rows[0], "fiscal_quarter": 5}, {**rows[0], "period_end_date": "bad"}]
        result = context(rows)
        self.assertEqual(result["reported_periods"], 5)
        self.assertEqual(result["latest_period_end"], "2026-09-30")
        self.assertEqual(result["ttm_revenue"], 420)

    def test_empty_financials_and_old_report_are_explicit(self):
        empty = context([])
        self.assertEqual(empty["reported_periods"], 0)
        self.assertIn("reported_financials_unavailable", empty["flags"])
        self.assertIsNone(empty["latest_period_end"])
        self.assertIn("reported_period_old", context([quarter(2026, 1, 100, 10)])["flags"])

    def test_observation_stamp_is_not_historical_publication_or_vintage(self):
        result = context(current_quarters())
        self.assertEqual(result["observed_at"], NOW.isoformat())
        self.assertFalse(result["historical_backtest_eligible"])
        self.assertIn("publication timestamps", result["availability"])
        self.assertIn("restatement vintages", result["availability"])
        self.assertIn("publication_vintages", result["unavailable_metrics"])
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            context(current_quarters(), as_of=NOW.replace(tzinfo=None))

    def test_input_records_are_unchanged(self):
        rows = current_quarters()
        before = deepcopy(rows)
        context(rows)
        self.assertEqual(rows, before)


class AnalystEvidenceTests(unittest.TestCase):
    def test_fresh_analyst_snapshot_is_dated_and_has_no_invented_horizon(self):
        ratings = {"updated_at": "2026-11-17T20:00:00Z", "num_buy_ratings": 10,
                   "num_hold_ratings": 3, "num_sell_ratings": 2,
                   "low_price_target": "90", "mean_price_target": "120", "high_price_target": "150"}
        result = context(ratings=ratings)["analyst_context"]
        self.assertEqual(result["updated_at"], "2026-11-17T20:00:00+00:00")
        self.assertEqual((result["buy_count"], result["hold_count"], result["sell_count"]), (10, 3, 2))
        self.assertEqual((result["low_target"], result["mean_target"], result["high_target"]), (90, 120, 150))
        self.assertIn("does not specify the target horizon", result["horizon"])
        self.assertIn("do not establish a three-session move", result["horizon"])

    def test_ninety_day_boundary_is_inclusive(self):
        stamp = NOW-timedelta(days=90)
        self.assertIsNotNone(context(ratings={"updated_at": stamp.isoformat()})["analyst_context"])
        old = {"updated_at": (stamp-timedelta(seconds=1)).isoformat()}
        self.assertIsNone(context(ratings=old)["analyst_context"])

    def test_missing_naive_malformed_future_and_stale_ratings_rejected(self):
        for stamp in (None, "2026-11-17T20:00:00", "not a date",
                      (NOW+timedelta(seconds=1)).isoformat(), (NOW-timedelta(days=91)).isoformat()):
            with self.subTest(timestamp=stamp):
                result = context(ratings={"updated_at": stamp, "mean_price_target": 9999})
                self.assertIsNone(result["analyst_context"])
                self.assertIn("analyst_timestamp_missing_stale_or_future", result["flags"])


if __name__ == "__main__":
    unittest.main()
