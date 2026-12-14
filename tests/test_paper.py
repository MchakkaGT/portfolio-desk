import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from robinhood_review.paper import PaperBook


class PaperBookTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "paper.sqlite"
        self.now = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)
        self.book = PaperBook(self.path, clock=lambda: self.now)

    def prediction(self, *, instrument=None, **extra):
        return self.book.predict({
            "symbol": "XYZ", "strategy": "earnings test", "direction": "up",
            "horizon_days": 1, "thesis": "Observe the response to guidance.",
            "exit_plan": "Close if the planned downside threshold is reached.",
            "instrument": instrument or {"kind": "stock", "symbol": "XYZ"},
            "evidence": {"indicators": {"rsi": "57.6"}, "as_of": self.now.isoformat()},
            **extra,
        })

    def quote(self, bid, ask, *, instrument_id="XYZ", **extra):
        return {"bid": bid, "ask": ask, "instrument_id": instrument_id,
                "as_of": self.now.isoformat(), "source": "fixture", **extra}

    def test_cash_round_trip_fills_and_benchmark_account_for_costs(self):
        self.assertEqual(self.book.summary()["cash"], "100000.00")
        self.assertFalse(self.path.exists())
        self.book.configure("1000")
        self.book.snapshot({"symbol": "SPY", "price": "500", "as_of": self.now.isoformat(), "source": "fixture"})
        pred = self.prediction(expected_return_pct="10")
        entry = self.book.open(pred["id"], self.quote("9.90", "10", benchmark_price="500"),
                               10, fee="1", slippage_bps=10)
        self.assertEqual(entry["price"], "10.010000")
        self.assertEqual(self.book.summary()["buying_power"], "898.90")
        self.assertEqual(self.book.summary()["unrealized_pnl"], "-2.10")
        self.now += timedelta(minutes=3)
        self.assertIsNone(self.book.summary()["equity"])
        self.book.mark(entry["id"], self.quote("11.10", "11.30"))
        self.assertEqual(self.book.summary()["unrealized_pnl"], "9.90")
        exit_ = self.book.close(entry["id"], self.quote("11", "11.20", benchmark_price="505"),
                                fee="1", slippage_bps=10)
        self.assertEqual(exit_["price"], "10.989000")
        self.book.snapshot({"symbol": "SPY", "price": "505", "as_of": self.now.isoformat(), "source": "fixture"})
        state = self.book.summary()
        self.assertEqual(state["realized_pnl"], "7.79")
        self.assertEqual(state["cash"], "1007.79")
        self.assertEqual(state["benchmark"]["active_return_pct"], "-0.221000")
        self.assertEqual(state["trade_history"][0]["benchmark_return_pct"], "1.000000")
        self.assertEqual(state["trade_history"][0]["prediction"]["thesis"], pred["thesis"])
        review = self.book.review(entry["id"], {
            "assessment": "Price rose, but the fill return lagged the expected return.",
            "unknowns": ["The single result cannot isolate the cause."],
        })
        self.assertEqual(self.book.get_position(entry["id"])["reviews"][0]["id"], review["id"])
        self.assertEqual(self.book.get_position(entry["id"])["realized_pnl"], "7.79")
        with self.assertRaisesRegex(ValueError, "already closed"):
            self.book.close(entry["id"], self.quote("11", "11.20"))

    def test_preregistration_is_immutable_and_first_outcome_scores(self):
        pred = self.prediction(reference_price="100", confidence=".75", expected_underlying_return_pct="2")
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("UPDATE predictions SET data='{}' WHERE id=?", (pred["id"],))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("DELETE FROM predictions WHERE id=?", (pred["id"],))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("INSERT OR REPLACE INTO predictions VALUES (?, ?, '{}')",
                           (pred["id"], pred["created_at"]))
        observation = {"observed_at": self.now.isoformat(), "underlying_price": "103", "source": "fixture"}
        with self.assertRaisesRegex(ValueError, "planned horizon"):
            self.book.observe(pred["id"], observation)
        self.now += timedelta(days=1)
        observation["observed_at"] = self.now.isoformat()
        outcome = self.book.observe(pred["id"], observation)
        self.assertTrue(outcome["direction_correct"])
        self.assertEqual(outcome["expected_return_error_pct"], "1.000000")
        self.now += timedelta(minutes=1)
        self.book.observe(pred["id"], {**observation, "observed_at": self.now.isoformat(), "underlying_price": "90"})
        state = self.book.summary()
        self.assertEqual(state["prediction_accuracy"], {"observations": 1, "correct": 1})
        self.assertEqual(state["confidence_calibration"]["brier_score"], "0.062500")
        self.assertEqual(len(self.book.get_prediction(pred["id"])["observations"]), 2)
        self.now += timedelta(days=2)
        with self.assertRaisesRegex(ValueError, "24 hours"):
            self.book.observe(pred["id"], {**observation, "observed_at": self.now.isoformat()})
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("UPDATE events SET data='{}' WHERE id=?", (outcome["id"],))

    def test_option_requires_liquidity_and_expires_from_observed_underlying(self):
        option = {"kind": "option", "symbol": "XYZ", "option_type": "call", "strike": "100",
                  "expiration": "2026-11-13", "contract_id": "contract"}
        pred = self.prediction(instrument=option, max_loss_usd="400")
        quoted = self.quote("1.40", "1.50", instrument_id="contract")
        with self.assertRaisesRegex(ValueError, "displayed size"):
            self.book.open(pred["id"], quoted, 1)
        with self.assertRaisesRegex(ValueError, "exceeds displayed"):
            self.book.open(pred["id"], {**quoted, "ask_size": 1}, 2)
        with self.assertRaisesRegex(ValueError, "recorded risk budget"):
            self.book.open(pred["id"], {**quoted, "ask_size": 10}, 3)
        entry = self.book.open(pred["id"], {**quoted, "ask_size": 10}, 2, fee="1.30")
        self.assertEqual(self.book.summary()["cash"], "99698.70")
        self.now = datetime(2026, 11, 13, 21, 1, tzinfo=timezone.utc)
        self.assertEqual(self.book.get_position(entry["id"])["quote_status"], "awaiting_settlement")
        close = self.book.settle(entry["id"], {
            "observed_at": datetime(2026, 11, 13, 21, 0, tzinfo=timezone.utc).isoformat(),
            "underlying_price": "104", "source": "fixture official close",
        })
        self.assertEqual(close["reason"], "expiration_cash_equivalent")
        self.assertEqual(self.book.summary()["realized_pnl"], "498.70")

    def test_stale_and_wrong_market_quotes_are_rejected_and_stop_requires_current_bid(self):
        pred = self.prediction(stop_loss_pct="10")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.book.open(pred["id"], self.quote("9", "10", instrument_id="WRONG"), 1)
        stale = self.quote("9", "10", as_of=(self.now - timedelta(seconds=121)).isoformat())
        with self.assertRaisesRegex(ValueError, "stale"):
            self.book.open(pred["id"], stale, 1)
        with self.assertRaisesRegex(ValueError, "regular U.S. session"):
            self.book.open(pred["id"], self.quote("9", "10", market_open=False), 1)
        with self.assertRaisesRegex(ValueError, "did not approve"):
            self.book.open(pred["id"], self.quote("9", "10"), 1, validation={"can_paper_trade": False})
        entry = self.book.open(pred["id"], self.quote("9.90", "10"), 1)
        with self.assertRaisesRegex(ValueError, "already has"):
            self.book.open(pred["id"], self.quote("9.90", "10"), 1)
        self.now += timedelta(minutes=1)
        self.assertEqual(self.book.exit_reason(entry["id"], self.quote("8.70", "8.80")), "stop_loss")
        self.assertIsNone(self.book.exit_reason(entry["id"], self.quote("9.50", "9.65")))
