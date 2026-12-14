import json
import math
import unittest
from datetime import date, datetime, time, timedelta

from robinhood_review.market_sessions import EASTERN, regular_close
from robinhood_review.paper_policy import swing_scenarios
from robinhood_review.signal_evidence import analyze_history


def fixture(count=240):
    rows = []
    day = date(2026, 1, 2)
    price = benchmark = 100
    while len(rows) < count:
        if regular_close(day):
            i = len(rows)
            benchmark *= 1 + (.001 if i % 7 < 4 else -.0006)
            price *= 1 + (.006 if i % 8 < 5 else -.005)
            rows.append({"date": day.isoformat(), "close": price, "benchmark_close": benchmark})
        day += timedelta(days=1)
    return rows


class SignalEvidenceTests(unittest.TestCase):
    def test_future_prices_and_future_invalid_data_cannot_change_evidence(self):
        rows = fixture()
        cutoff = datetime.combine(date.fromisoformat(rows[179]["date"]), time(16), EASTERN)
        expected = analyze_history(rows[:180], as_of=cutoff)
        changed = rows[:180] + [{**row, "close": "unusable", "benchmark_close": -5} for row in rows[180:]]
        self.assertEqual(analyze_history(changed, as_of=cutoff), expected)
        self.assertLessEqual(datetime.fromisoformat(expected["last_completed_at"]), cutoff)
        self.assertLess(len(json.dumps(expected).encode()), 24000)

    def test_holdout_does_not_change_training_decisions(self):
        rows = fixture()
        cutoff = datetime.combine(date.fromisoformat(rows[-1]["date"]), time(16), EASTERN)
        original = analyze_history(rows, as_of=cutoff)["walk_forward"]
        split = int(len(rows) * .7)
        mutated = rows[:split] + [{**row, "close": row["close"] * (1 + (i % 2) * .3)} for i, row in enumerate(rows[split:])]
        alternate = analyze_history(mutated, as_of=cutoff)["walk_forward"]
        for field in ("training_end", "training_windows", "training_states", "eligible_training_states"):
            self.assertEqual(original[field], alternate[field])
        self.assertFalse(original["parameters_fitted_on_holdout"])
        self.assertEqual(original["holdout_windows"], (len(rows) - 1 - split) // 3)
        self.assertLess(original["training_end"], original["holdout_start"])

    def test_costs_uncertainty_and_sparse_samples_are_explicit(self):
        rows = fixture(80)
        cutoff = datetime.combine(date.fromisoformat(rows[-1]["date"]), time(16), EASTERN)
        result = analyze_history(rows, as_of=cutoff, costs_bps=25)
        sample = result["conditional"]
        self.assertFalse(sample["eligible"])
        self.assertEqual(sample["minimum_samples"], 20)
        all_ = result["unconditional"]
        self.assertEqual(all_["sample_size"], (len(rows) - 1) // 3)
        self.assertLess(all_["mean_net_return_pct"], all_["mean_gross_return_pct"])
        self.assertLessEqual(all_["net_return_p05_pct"], all_["net_return_p10_pct"])
        self.assertLessEqual(all_["expected_shortfall_10_pct"], all_["net_return_p10_pct"])
        self.assertEqual(len(all_["mean_net_return_interval_95_pct"]), 2)
        legacy_scenarios, _ = swing_scenarios(rows)
        legacy_mean = sum(float(row["move_pct"]) * float(row["weight"]) for row in legacy_scenarios)
        self.assertAlmostEqual(all_["mean_gross_return_pct"], legacy_mean, places=5)

    def test_weekly_features_exclude_the_incomplete_current_week(self):
        rows = fixture(100)
        friday = next(i for i in range(80, 100) if date.fromisoformat(rows[i]["date"]).weekday() == 4)
        day = date.fromisoformat(rows[friday]["date"])
        before = analyze_history(rows, as_of=datetime.combine(day, time(15), EASTERN))
        after = analyze_history(rows, as_of=datetime.combine(day, time(16), EASTERN))
        self.assertEqual(after["multi_timeframe"]["weekly"]["completed_weeks"],
                         before["multi_timeframe"]["weekly"]["completed_weeks"] + 1)
        self.assertEqual(after["multi_timeframe"]["daily"]["momentum_5_pct"],
                         round((rows[friday]["close"] / rows[friday - 5]["close"] - 1) * 100, 6))

    def test_missing_session_does_not_create_a_three_session_return(self):
        rows = fixture(80)
        cutoff = datetime.combine(date.fromisoformat(rows[-1]["date"]), time(16), EASTERN)
        intact = analyze_history(rows, as_of=cutoff)
        missing = analyze_history(rows[:54] + rows[55:], as_of=cutoff)
        self.assertIsNone(missing["regime"])
        self.assertEqual(missing["conditional"]["sample_size"], 0)
        self.assertLess(missing["unconditional"]["sample_size"], intact["unconditional"]["sample_size"])

    def test_bad_visible_prices_and_naive_cutoff_are_rejected(self):
        rows = fixture(5)
        cutoff = datetime.combine(date.fromisoformat(rows[-1]["date"]), time(16), EASTERN)
        with self.assertRaises(ValueError):
            analyze_history([{**rows[-1], "close": math.inf}], as_of=cutoff)
        with self.assertRaises(ValueError):
            analyze_history(rows, as_of=cutoff.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            analyze_history(rows, as_of=cutoff, costs_bps=-1)
        empty = analyze_history([], as_of=cutoff)
        self.assertEqual(empty["history_sessions"], 0)
        self.assertIsNone(empty["conditional"]["mean_net_return_pct"])


if __name__ == "__main__":
    unittest.main()
