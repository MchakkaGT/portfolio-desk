import contextlib
from copy import deepcopy
from datetime import date, timedelta
import importlib.util
import io
import json
import unittest
from unittest.mock import patch

from robinhood_review.quant_reference import benchmark, main
from robinhood_review.quant import technical_analysis


def history(count=50):
    day, rows = date(2026, 8, 3), []
    while len(rows) < count:
        if day.weekday() < 5:
            i = len(rows)
            rows.append({"date": day.isoformat(), "open": 100+i, "high": 102+i,
                         "low": 99+i, "close": 101+i, "volume": 1000+i,
                         "benchmark_close": 400+i})
        day += timedelta(days=1)
    return rows


AS_OF = "2026-12-31T23:00:00Z"


class ReferenceTests(unittest.TestCase):
    def test_costs_next_open_three_intervals_and_no_overlap(self):
        rows = history()
        result = benchmark(rows, as_of=AS_OF)
        trades = result["results"]["reference"]["trades"]
        self.assertGreater(len(trades), 1)
        first = trades[0]
        self.assertEqual((first["signal_index"], first["entry_index"], first["exit_index"]), (20, 21, 24))
        self.assertAlmostEqual(first["entry_price"], 121*1.0005)
        self.assertAlmostEqual(first["exit_price"], 124*.9995)
        self.assertAlmostEqual(first["net_return"], (124*.9995)/(121*1.0005)-1)
        for previous, current in zip(trades, trades[1:]):
            self.assertGreater(current["entry_index"], previous["exit_index"])
        self.assertLess(first["features_as_of"], first["entry_at"])
        self.assertLess(first["entry_at"], first["outcome_at"])
        self.assertLess(first["outcome_at"], first["label_available_at"])

    def test_as_of_filters_future_before_any_value_reads(self):
        rows = history()
        cutoff = rows[35]["date"]+"T20:00:00Z"
        baseline = benchmark(rows, as_of=cutoff)
        altered = deepcopy(rows)
        for row in altered[36:]:
            row["close"] = "unavailable future price"
        self.assertEqual(baseline, benchmark(altered, as_of=cutoff))
        self.assertEqual(baseline["bar_count"], 36)
        self.assertLessEqual(baseline["results"]["reference"]["trades"][-1]["exit_index"], 35)

    def test_current_bar_cannot_enter_before_its_completed_close(self):
        rows = history()
        result = benchmark(rows, as_of=rows[35]["date"]+"T19:59:59Z")
        self.assertEqual(result["bar_count"], 35)

    def test_weak_benchmark_or_flat_stock_passes(self):
        rows = history()
        for i, row in enumerate(rows):
            row["benchmark_close"] = 400-i
        self.assertEqual(benchmark(rows, as_of=AS_OF)["results"]["reference"]["trade_count"], 0)
        for row in rows:
            row.update(open=100, high=100, low=100, close=100, benchmark_close=400)
        self.assertEqual(benchmark(rows, as_of=AS_OF)["results"]["reference"]["trade_count"], 0)

    def test_frozen_indicators_match_current_native_calculations(self):
        rows = history()
        native_bars = [dict(row, timestamp=row["date"]+"T20:00:00Z") for row in rows]
        native = technical_analysis(native_bars, as_of=AS_OF)
        frozen = benchmark(rows, as_of=AS_OF)["latest_indicators"]
        self.assertAlmostEqual(frozen["sma20"], native["sma"]["20"])
        self.assertAlmostEqual(frozen["roc20_pct"], native["momentum_20_pct"], places=7)

    def test_bad_data_is_explicit_and_reference_does_not_import_optional_tools(self):
        with patch("robinhood_review.quant_reference.importlib.import_module", side_effect=AssertionError):
            self.assertEqual(benchmark(history(), as_of=AS_OF)["results"]["reference"]["status"], "ok")
        rows = history()
        rows.append(deepcopy(rows[0]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            benchmark(rows, as_of=AS_OF)
        with self.assertRaises(ValueError):
            benchmark(history(), as_of="2026-12-31T23:00:00")

    def test_optional_dependency_absence_is_explicit(self):
        with patch("robinhood_review.quant_reference.importlib.import_module",
                   side_effect=ModuleNotFoundError("not installed", name="vectorbt")):
            result = benchmark(history(), as_of=AS_OF, engine="vectorbt")
        self.assertEqual(result["results"]["vectorbt"]["status"], "unavailable")
        self.assertEqual(result["results"]["reference"]["status"], "ok")
        with patch("robinhood_review.quant_reference.importlib.import_module",
                   side_effect=ImportError("Native library blocked by host policy")):
            blocked = benchmark(history(), as_of=AS_OF, engine="vectorbt")
        self.assertEqual(blocked["results"]["vectorbt"]["error_type"], "ImportError")

    def test_cli_uses_stdin_and_writes_only_json_stdout(self):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps({"history": history()}))), contextlib.redirect_stdout(output):
            self.assertEqual(main(["--as-of", AS_OF]), 0)
        self.assertEqual(json.loads(output.getvalue())["strategy_version"], "frozen-momentum20-spy-sma20-open3-v1")


@unittest.skipUnless(importlib.util.find_spec("vectorbt"), "optional vectorbt not installed")
class VectorBTTests(unittest.TestCase):
    def test_no_trade_bars_are_ignored_without_rejected_orders(self):
        rows = history(80)
        for i, row in enumerate(rows):
            row["benchmark_close"] = 400 - i
        result = benchmark(rows, as_of=AS_OF, engine="vectorbt")
        self.assertEqual(result["results"]["vectorbt"]["status"], "matched")
        self.assertEqual(result["results"]["vectorbt"]["trade_count"], 0)
        self.assertEqual(result["results"]["vectorbt"]["net_pnl_one_share"], 0)

    def test_real_adapter_matches_independent_accounting_oracle(self):
        result = benchmark(history(80), as_of=AS_OF, engine="vectorbt")
        self.assertEqual(result["results"]["vectorbt"]["status"], "matched")
        self.assertGreater(result["results"]["vectorbt"]["trade_count"], 0)

    def test_flat_opens_are_loss_after_both_execution_costs(self):
        rows = history(80)
        for row in rows:
            row.update(open=100, low=99)
        result = benchmark(rows, as_of=AS_OF, engine="vectorbt")
        self.assertEqual(result["results"]["vectorbt"]["status"], "matched")
        self.assertLess(result["results"]["vectorbt"]["net_pnl_one_share"], 0)


@unittest.skipUnless(importlib.util.find_spec("pandas_ta_classic"), "optional pandas-ta-classic not installed")
class PandasTATests(unittest.TestCase):
    def test_real_adapter_matches_frozen_sma_and_momentum(self):
        result = benchmark(history(80), as_of=AS_OF, engine="pandas-ta")
        self.assertEqual(result["results"]["pandas-ta"]["status"], "matched")
        self.assertEqual(result["results"]["pandas-ta"]["samples"], 60)

    def test_rsi_difference_is_measured_without_forcing_parity(self):
        rows = history(80)
        for i, row in enumerate(rows):
            row["close"] += 3 if i % 3 else -2
            row["high"], row["low"] = max(row["open"], row["close"])+1, min(row["open"], row["close"])-1
        result = benchmark(rows, as_of=AS_OF, engine="pandas-ta")["results"]["pandas-ta"]
        self.assertEqual(result["status"], "matched")
        self.assertFalse(result["rsi_comparison"]["parity_required"])
        self.assertGreaterEqual(result["rsi_comparison"]["max_absolute_difference"], 0)
        for row in rows:
            row.update(open=100, close=100, high=100, low=100)
        result = benchmark(rows, as_of=AS_OF, engine="pandas-ta")["results"]["pandas-ta"]
        self.assertEqual(result["rsi_comparison"]["native_latest"], 50)
        self.assertEqual(result["rsi_comparison"]["pandas_ta_latest"], 0)
        self.assertGreater(result["rsi_comparison"]["max_absolute_difference"], 0)


if __name__ == "__main__":
    unittest.main()
