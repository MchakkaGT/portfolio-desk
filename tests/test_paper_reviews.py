import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from robinhood_review.paper import PaperBook
from robinhood_review.paper_reviews import EXECUTION_REVIEW, FORECAST_REVIEW, learning_context, review_closed_trades


class PaperReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
        self.path = Path(directory.name) / "paper.sqlite3"
        self.book = PaperBook(self.path, clock=lambda: self.now)

    def prediction(self):
        return self.book.predict({
            "symbol": "XYZ", "instrument": {"kind": "stock", "symbol": "XYZ"},
            "strategy": "private strategy", "direction": "up", "horizon_days": 1,
            "thesis": "private thesis", "evidence": {"as_of": self.now.isoformat()},
            "exit_plan": "Exit after the stated hour", "exit_after": (self.now + timedelta(hours=1)).isoformat(),
            "expected_underlying_return_pct": "2", "expected_return_pct": "2",
            "max_loss_usd": "200", "reference_price": "100", "confidence": ".7",
        })

    def quote(self, bid, ask, *, benchmark_price="500"):
        return {"instrument_id": "XYZ", "source": "test quote", "as_of": self.now.isoformat(),
                "bid": bid, "ask": ask, "benchmark_price": benchmark_price}

    def test_reviews_close_and_first_forecast_once_across_restarts(self):
        prediction = self.prediction()
        fill = self.book.open(prediction["id"], self.quote("99", "101"), 1,
                              validation={"can_paper_trade": True})
        self.now += timedelta(hours=1, seconds=3)
        self.book.close(fill["id"], self.quote("99.30", "100", benchmark_price="505"), reason="time")
        self.book.observe(prediction["id"], {"observed_at": self.now.isoformat(),
                                             "underlying_price": "101", "source": "test price"})

        result = review_closed_trades(self.book)
        self.assertEqual(len(result["review_ids"]), 2)
        reopened = PaperBook(self.path, clock=lambda: self.now)
        self.assertEqual(review_closed_trades(reopened)["review_ids"], [])
        reviews = reopened.get_position(fill["id"])["reviews"]
        self.assertEqual([r["automated_policy"] for r in reviews], [EXECUTION_REVIEW, FORECAST_REVIEW])
        self.assertIn("3.0 seconds after", reviews[0]["assessment"])
        self.assertIn("SPY moved 1.000000%", reviews[0]["assessment"])
        self.assertIn("forecast matched", reviews[1]["assessment"])
        self.assertIn("execution lost money", reviews[1]["assessment"])
        group = result["learning_context"]["cohorts"][0]
        self.assertEqual(group["losses_with_correct_direction"], 1)
        self.assertEqual(group["mean_absolute_magnitude_error_pp"], 1)
        report = json.dumps(result["learning_context"])
        for private_value in ("XYZ", "private strategy", "private thesis", "2026-11-12"):
            self.assertNotIn(private_value, report)

    def test_early_exit_can_receive_a_horizon_review_later(self):
        prediction = self.prediction()
        fill = self.book.open(prediction["id"], self.quote("99", "101"), 1)
        self.now += timedelta(minutes=5)
        self.book.close(fill["id"], self.quote("97", "98"))
        self.assertEqual(len(review_closed_trades(self.book)["review_ids"]), 1)
        self.assertEqual(self.book.get_position(fill["id"])["reviews"][0]["automated_policy"], EXECUTION_REVIEW)
        self.assertEqual(learning_context(self.book.summary())["cohorts"][0]["direction_observations"], 0)

        self.now += timedelta(minutes=55)
        self.book.observe(prediction["id"], {"observed_at": self.now.isoformat(),
                                             "underlying_price": "97", "source": "test price"})
        self.assertEqual(len(review_closed_trades(self.book)["review_ids"]), 1)
        self.assertEqual(self.book.get_position(fill["id"])["reviews"][1]["automated_policy"], FORECAST_REVIEW)

    def test_empty_cohorts_report_sample_sizes_and_unknown_returns(self):
        context = learning_context(self.book.summary())
        self.assertEqual([r["instrument_group"] for r in context["cohorts"]], ["shares", "long_calls", "long_puts"])
        for row in context["cohorts"]:
            self.assertEqual(row["closed_trades"], 0)
            self.assertEqual(row["matched_spy_trades"], 0)
            self.assertIsNone(row["mean_net_trade_return_pct"])
            self.assertIsNone(row["mean_absolute_magnitude_error_pp"])


if __name__ == "__main__":
    unittest.main()
