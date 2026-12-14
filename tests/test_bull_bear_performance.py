import copy
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from robinhood_review.bull_bear_performance import performance


CAPTURE = "2026-12-07T15:00:00+00:00"
ENTRY = "2026-12-07T15:05:00+00:00"
EXIT = "2026-12-10T15:30:00+00:00"
CUTOFF = "2026-12-10T22:00:00+00:00"


def fixture():
    def arm(strategy, expected, finished):
        return {"output": {"ticker": "XYZ", "strategy": strategy,
                           "direction": "up" if expected > .25 else "down", "expected_underlying_pct": expected,
                           "confidence": .7}, "finished_at": finished, "forecast": {"status": "recorded"}}
    return {"case_id": "case-one", "packet": {"captured_at": CAPTURE, "source_job_id": "source-job",
            "risk_constraints": {"shadow_cash_allocation_pct": 10, "maximum_positions": 3,
                "slippage_bps_per_side": "5", "half_spread_bps_per_side": 10,
                "stress_half_spread_bps_per_side": 25, "instrument": "regular-session long shares"},
            "benchmark": {"price": "500", "as_of": CAPTURE},
            "input": {"ticker": "XYZ", "trade_kind": "market", "allowed_strategies": ["shares", "pass"],
                      "forecast_reference": {"price": "100", "as_of": CAPTURE}, "forecast_horizon": EXIT}},
            "arms": {"baseline": arm("pass", -1, "2026-12-07T15:00:30+00:00"),
                     "enhanced": arm("shares", 5, "2026-12-07T15:01:00+00:00")}}


def book(report, arm="enhanced", cost="normal"):
    return report["comparisons"][cost]["cohorts"]["test"]["simulations"]["paired_complete_analysis"]["books"][arm]


class BullBearPerformanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "intraday.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE intraday_bars(ticker TEXT,start_at TEXT,completed_at TEXT,observed_at TEXT,"
                       "recorded_at TEXT,market_session TEXT,open TEXT,close TEXT,PRIMARY KEY(ticker,start_at))")
        self.bar("XYZ", ENTRY, 100)
        self.bar("SPY", ENTRY, 500)
        self.bar("XYZ", EXIT, 105)
        self.bar("SPY", EXIT, 502)
        for day in (7, 8, 9):
            at = f"2026-12-{day:02}T20:55:00+00:00"
            self.bar("XYZ", at, 100 + day - 7)
            self.bar("SPY", at, 500 + day - 7)

    def bar(self, ticker, start, price, *, observed=None, recorded=None):
        at = datetime.fromisoformat(start)
        end = at + timedelta(minutes=5)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO intraday_bars VALUES(?,?,?,?,?,?,?,?)",
                       (ticker, at.isoformat(timespec="microseconds"), end.isoformat(), observed or end.isoformat(),
                        recorded or observed or end.isoformat(), "regular", str(price), str(price)))

    def report(self, record=None, **kwargs):
        return performance(self.root, [record or fixture()], as_of=kwargs.pop("as_of", CUTOFF), **kwargs)

    def test_shared_post_decision_entry_costs_cash_and_spy_are_traceable(self):
        self.bar("XYZ", CAPTURE, 50)  # Earlier open must never be a fill.
        original = fixture()
        before = copy.deepcopy(original)
        report = self.report(original)
        self.assertEqual(report["coverage"]["matured_matched_cases"], 1)
        self.assertEqual(report["cases"][0]["entry_proxy"]["stock_open"], 100)
        self.assertEqual(report["cases"][0]["exit_proxy"]["stock_open"], 105)
        trade = book(report)["trades"][0]
        self.assertGreater(trade["entry_price"], 100)
        self.assertLess(trade["exit_price"], 105)
        self.assertGreater(trade["debit"], 500)
        self.assertLessEqual(trade["debit"], 3000)
        self.assertGreater(book(report)["net_pnl"], 0)
        self.assertGreater(book(report)["modeled_execution_cost_usd"], 0)
        self.assertEqual(book(report, "baseline")["net_pnl"], 0)
        self.assertEqual(book(report, "cash")["net_pnl"], 0)
        self.assertLess(book(report, cost="stress")["net_pnl"], book(report)["net_pnl"])
        self.assertGreater(book(report, cost="stress")["modeled_execution_cost_usd"],
                           book(report)["modeled_execution_cost_usd"])
        self.assertIsNotNone(book(report)["matched_notional_spy"]["net_pnl"])
        self.assertTrue(book(report)["risk"]["daily_panel_complete"])
        self.assertEqual(original, before)

    def test_exact_horizon_must_mature_and_future_values_are_not_read(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE intraday_bars SET open='not-a-number' WHERE start_at=?",
                       (datetime.fromisoformat(EXIT).isoformat(timespec="microseconds"),))
        report = self.report(as_of="2026-12-09T22:00:00+00:00")
        self.assertEqual(report["coverage"]["statuses"], {"pending_horizon": 1})
        self.assertEqual(book(report)["completed_trade_count"], 0)
        self.assertEqual(report["status"], "no_matured_matched_outcomes")

    def test_late_observed_or_late_recorded_prices_cannot_score_earlier_cutoff(self):
        for column in ("observed_at", "recorded_at"):
            with self.subTest(column=column):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE intraday_bars SET observed_at='2026-12-10T15:35:00+00:00',"
                               "recorded_at='2026-12-10T15:35:00+00:00' WHERE ticker='XYZ' AND start_at=?",
                               (datetime.fromisoformat(EXIT).isoformat(timespec="microseconds"),))
                    db.execute(f"UPDATE intraday_bars SET {column}=? WHERE ticker='XYZ' AND start_at=?",
                               ("2026-12-11T01:00:00+00:00", datetime.fromisoformat(EXIT).isoformat(timespec="microseconds")))
                report = self.report()
                self.assertEqual(report["coverage"]["statuses"], {"missing_stock_horizon_bar": 1})
                self.assertEqual(book(report)["completed_trade_count"], 0)

    def test_missing_exact_bar_or_benchmark_stays_unknown(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM intraday_bars WHERE ticker='XYZ' AND start_at=?",
                       (datetime.fromisoformat(EXIT).isoformat(timespec="microseconds"),))
        self.bar("XYZ", "2026-12-10T15:35:00+00:00", 150)
        self.assertEqual(self.report()["coverage"]["statuses"], {"missing_stock_horizon_bar": 1})
        self.bar("XYZ", EXIT, 105)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM intraday_bars WHERE ticker='SPY' AND start_at=?",
                       (datetime.fromisoformat(EXIT).isoformat(timespec="microseconds"),))
        self.assertEqual(self.report()["coverage"]["statuses"], {"missing_spy_horizon_bar": 1})

    def test_partial_arms_and_options_are_not_investment_passes(self):
        partial = fixture()
        del partial["arms"]["enhanced"]
        self.assertEqual(self.report(partial)["coverage"]["statuses"], {"incomplete_or_unscorable_pair": 1})
        option = fixture()
        option["packet"]["input"]["allowed_strategies"].append("call")
        option["arms"]["enhanced"]["output"]["strategy"] = "call"
        self.assertEqual(self.report(option)["coverage"]["statuses"], {"unsupported_option_decision": 1})

    def test_regular_three_session_and_frozen_risk_are_required(self):
        for edit, expected in (
            (lambda r: r["packet"]["input"].update(trade_kind="earnings"), "unsupported_instrument_or_event"),
            (lambda r: r["packet"]["input"].update(forecast_horizon="2026-12-11T15:30:00+00:00"), "unsupported_session_or_horizon"),
            (lambda r: r["packet"]["risk_constraints"].update(shadow_cash_allocation_pct=20), "incompatible_frozen_risk_protocol"),
            (lambda r: r["packet"]["input"]["forecast_reference"].update(as_of="2026-12-07T14:00:00+00:00"), "invalid_input_or_bar"),
        ):
            with self.subTest(expected=expected):
                record = fixture()
                edit(record)
                self.assertEqual(self.report(record)["coverage"]["statuses"], {expected: 1})

    def test_future_arm_output_and_prior_or_delayed_bar_cannot_be_used(self):
        record = fixture()
        record["arms"]["enhanced"].update(finished_at="2026-12-11T15:00:00+00:00", output="future output must not be read")
        self.assertEqual(self.report(record)["coverage"]["statuses"], {"decision_timing_unavailable": 1})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM intraday_bars WHERE start_at=?", (datetime.fromisoformat(ENTRY).isoformat(timespec="microseconds"),))
        self.bar("XYZ", "2026-12-07T15:10:00+00:00", 100)
        self.assertEqual(self.report()["coverage"]["statuses"], {"missing_stock_entry_bar": 1})

    def test_finished_exactly_on_a_boundary_requires_the_following_bar(self):
        record = fixture()
        record["arms"]["enhanced"]["finished_at"] = ENTRY
        report = self.report(record)
        self.assertEqual(report["coverage"]["statuses"], {"missing_stock_entry_bar": 1})
        self.assertEqual(report["cases"][0]["entry_proxy_at"], "2026-12-07T15:10:00+00:00")
        pending = self.report(as_of="2026-12-07T15:06:00+00:00")
        self.assertEqual(pending["coverage"]["statuses"], {"pending_entry_bar": 1})

    def test_missing_daily_marks_keep_volatility_unknown_and_no_writes_occur(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM intraday_bars WHERE start_at LIKE '%20:55:%'")
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        report = self.report()
        self.assertIsNone(book(report)["risk"]["annualized_volatility_pct"])
        self.assertFalse(book(report)["risk"]["daily_panel_complete"])
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertFalse((self.root / "paper.sqlite3").exists())

    def test_duplicates_fail_and_missing_archive_is_not_created(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            performance(self.root, [fixture(), fixture()], as_of=CUTOFF)
        self.path.unlink()
        self.assertEqual(self.report()["coverage"]["statuses"], {"intraday_archive_unavailable": 1})
        self.assertFalse(self.path.exists())

    def test_linked_archives_are_rejected_before_sqlite_and_invalid_buy_is_blocked(self):
        with (patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)),
              patch("robinhood_review.bull_bear_performance.sqlite3.connect") as connect):
            with self.assertRaisesRegex(ValueError, "link or reparse"):
                self.report()
            connect.assert_not_called()
        record = fixture()
        record["arms"]["enhanced"]["output"].update(direction="down", expected_underlying_pct=-1)
        report = self.report(record)
        self.assertEqual(book(report)["blocked_counts"], {"forecast_direction_inconsistent": 1})
        self.assertEqual(book(report)["completed_trade_count"], 0)
        self.assertEqual(report["comparisons"]["normal"]["cohorts"]["test"]["matched_prediction"]["enhanced"]["direction_count"], 1)


if __name__ == "__main__":
    unittest.main()
