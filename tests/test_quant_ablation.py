from copy import deepcopy
from datetime import date, datetime, timedelta
import unittest

from robinhood_review.market_sessions import EASTERN, regular_close
from robinhood_review.paper_policy import swing_scenarios
from robinhood_review.paired_evaluation import compare
from robinhood_review.quant_ablation import build_opportunities, specification
from robinhood_review.signal_evidence import _net


def histories(count=300):
    day = date(2025, 9, 1)
    result = {"AAA": [], "BBB": [], "SPY": []}
    price, spy = 100, 400
    i = 0
    while len(result["AAA"]) < count:
        if (regular_close(day) if day.year >= 2026 else day.weekday() < 5):
            price *= 1.008 if i % 8 < 5 else .996
            spy *= 1.001 if i % 7 < 5 else .999
            for symbol in result:
                close = spy if symbol == "SPY" else price if symbol == "AAA" else price * .7
                result[symbol].append({"date": day.isoformat(),
                    "timestamp": datetime.combine(day, regular_close(day) or datetime.min.time().replace(hour=16), EASTERN).isoformat(),
                    "open": close * .999, "high": close * 1.01, "low": close * .99, "close": close,
                    "volume": 1_000_000})
            i += 1
        day += timedelta(days=1)
    return result


class QuantAblationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = histories()
        cls.cutoff = cls.data["AAA"][-1]["timestamp"]

    def build(self, data=None, **kwargs):
        return build_opportunities(data or self.data, as_of=kwargs.pop("as_of", self.cutoff), **kwargs)

    def test_same_opportunities_separate_forecasts_unknown_confidence(self):
        rows = self.build()
        self.assertGreater(len(rows), 20)
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        self.assertTrue(any(row["arms"]["baseline"]["action"] == "buy" for row in rows))
        for row in rows:
            self.assertEqual(set(row["arms"]), {"baseline", "enhanced"})
            self.assertIsNone(row["arms"]["baseline"]["confidence"])
            self.assertIsNone(row["arms"]["enhanced"]["confidence"])
            if row["arms"]["enhanced"]["action"] == "buy":
                self.assertEqual(row["arms"]["baseline"]["action"], "buy")
                self.assertGreaterEqual(row["features"]["conditional_samples"], 20)
                self.assertGreater(row["features"]["conditional_mean_interval_95_pct"][0], 0)
            self.assertFalse({"entry_open", "exit_open", "daily_marks", "outcome"} & row["features"].keys())

    def test_current_baseline_function_and_exact_common_costs(self):
        row = next(row for row in self.build() if row["ticker"] == "AAA" and row["arms"]["baseline"]["status"] == "evaluated")
        prefix = [bar for bar in self.data["AAA"] if datetime.fromisoformat(bar["timestamp"]) <= datetime.fromisoformat(row["prediction_at"])]
        scenarios, count = swing_scenarios(prefix[-80:])
        gross = sum(float(item["move_pct"]) * float(item["weight"]) for item in scenarios)
        self.assertEqual(row["features"]["legacy_samples"], count)
        self.assertAlmostEqual(row["features"]["legacy_mean_gross_pct"], gross)
        buy, sell = 1.001 * 1.0005, .999 * .9995
        exact_cost = 20000 * (buy - sell) / (buy + sell)
        self.assertAlmostEqual(_net(gross, exact_cost), ((1 + gross / 100) * sell / buy - 1) * 100)
        self.assertAlmostEqual(row["features"]["legacy_mean_net_pct"], _net(gross, exact_cost))

    def test_prefix_decisions_do_not_change_when_later_prices_change(self):
        original = self.build()
        pivot = datetime.fromisoformat(original[len(original) // 2]["prediction_at"])
        changed = deepcopy(self.data)
        for symbol, bars in changed.items():
            for bar in bars:
                if datetime.fromisoformat(bar["timestamp"]) > pivot:
                    for field in ("open", "high", "low", "close"):
                        bar[field] *= 1.5 if symbol == "AAA" else .8
        later = {row["id"]: row for row in self.build(changed)}
        for row in original:
            if datetime.fromisoformat(row["prediction_at"]) <= pivot:
                self.assertEqual(row["arms"], later[row["id"]]["arms"])
                self.assertEqual(row["features"], later[row["id"]]["features"])

    def test_future_unknown_values_are_not_read_before_availability(self):
        cutoff = self.data["AAA"][180]["timestamp"]
        expected = self.build(as_of=cutoff)
        changed = deepcopy(self.data)
        for bars in changed.values():
            for bar in bars[181:]:
                bar["close"] = "future-not-known"
                bar["volume"] = None
        self.assertEqual(self.build(changed, as_of=cutoff), expected)

    def test_horizon_chronology_and_pending_outcomes(self):
        for horizon in (3, 5, 10):
            rows = self.build(horizon=horizon)
            self.assertTrue(any(row["outcome"] is None for row in rows))
            known = next(row for row in rows if row["outcome"])
            outcome = known["outcome"]
            dates = [bar["date"] for bar in self.data["SPY"]]
            prediction_day = datetime.fromisoformat(known["prediction_at"]).astimezone(EASTERN).date().isoformat()
            index = dates.index(prediction_day)
            self.assertEqual(datetime.fromisoformat(outcome["entry_at"]).astimezone(EASTERN).date().isoformat(), dates[index + 1])
            self.assertEqual(datetime.fromisoformat(outcome["exit_at"]).astimezone(EASTERN).date().isoformat(), dates[index + 1 + horizon])
            self.assertLess(datetime.fromisoformat(known["features_as_of"]), datetime.fromisoformat(outcome["entry_at"]))
            self.assertLess(datetime.fromisoformat(outcome["exit_at"]), datetime.fromisoformat(outcome["label_available_at"]))
            self.assertEqual(specification(horizon)["baseline_history_sessions"], max(80, 20 * horizon + 1))

    def test_missing_history_stays_unavailable_and_monday_grid_is_common(self):
        data = deepcopy(self.data)
        del data["AAA"][120]
        rows = self.build(data)
        affected = [row for row in rows if row["ticker"] == "AAA" and row["arms"]["baseline"]["status"] == "unavailable"]
        self.assertTrue(affected)
        for row in affected:
            self.assertIsNone(row["arms"]["baseline"]["direction"])
            self.assertEqual(row["arms"]["enhanced"]["status"], "unavailable")
        self.assertTrue(all(datetime.fromisoformat(row["prediction_at"]).astimezone(EASTERN).weekday() == 0 for row in rows))

    def test_common_actual_close_grid_covers_cash_days_across_monday_holidays(self):
        rows = self.build()
        report = compare(rows, as_of=self.cutoff, validation_start="2026-05-01T00:00:00-04:00",
                         test_start="2026-08-01T00:00:00-04:00", bootstrap_samples=100)
        for row in rows:
            if row["outcome"]:
                label = datetime.fromisoformat(row["outcome"]["label_available_at"])
                self.assertTrue(all(datetime.fromisoformat(mark["at"]) <= label for mark in row["outcome"]["daily_marks"]))
        for cohort in report["cohorts"].values():
            if cohort["paired_complete_analysis"]:
                books = cohort["simulations"]["paired_complete_analysis"]["books"]
                self.assertTrue(books["baseline"]["risk"]["daily_panel_complete"])
                self.assertTrue(books["cash"]["risk"]["daily_panel_complete"])

    def test_invalid_horizons_and_bad_completed_prices_fail(self):
        with self.assertRaises(ValueError):
            self.build(horizon=4)
        with self.assertRaises(ValueError):
            self.build(half_spread_bps=-1)
        changed = deepcopy(self.data)
        changed["AAA"][10]["close"] = -1
        with self.assertRaises(ValueError):
            self.build(changed)


if __name__ == "__main__":
    unittest.main()
