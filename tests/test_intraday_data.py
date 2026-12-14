from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from robinhood_review.codex_mcp import CodexMcpError
from robinhood_review.intraday_data import BAR_INTERVAL, collect, detect, rotation_symbols


NOW = datetime.fromisoformat("2026-11-17T16:00:00+00:00")
FIRST = NOW - 9 * BAR_INTERVAL


def bars(start=FIRST, *, signal=1.2, signal_volume=2500, session="reg"):
    result = []
    for index in range(9):
        offset = max(0, index - 6)
        open_ = 100 + offset * signal / 3
        close = 100 + (offset + 1) * signal / 3 if index >= 6 else 100.05
        result.append({
            "begins_at": (start + index * BAR_INTERVAL).isoformat(),
            "open_price": str(open_),
            "high_price": str(max(open_, close) + 0.05),
            "low_price": str(min(open_, close) - 0.05),
            "close_price": str(close),
            "volume": signal_volume if index >= 6 else 1000,
            "session": session,
            "interpolated": False,
        })
    return result


class Broker:
    timeout = 2

    def __init__(self, payloads=None, failing=()):
        self.payloads = payloads or {}
        self.failing = failing
        self.requests = []

    def call(self, tool, params):
        self.requests.append((tool, params))
        if len(self.requests) in self.failing:
            raise CodexMcpError("test transport failure")
        start = datetime.fromisoformat(params["start_time"])
        end = datetime.fromisoformat(params["end_time"])
        count = (end - start) // BAR_INTERVAL
        return {"results": [
            {"symbol": symbol, "bounds": params["bounds"], "interval": "5minute",
             "bars": self.payloads.get(symbol, bars(start, signal=0 if symbol == "SPY" else 1.2)[:count])}
            for symbol in params["symbols"]
        ]}


class IntradayDataTests(unittest.TestCase):
    def test_matched_signal_and_partial_bar_exclusion(self):
        observations = bars()
        partial = {**observations[-1], "begins_at": NOW.isoformat(), "volume": 999999}
        row, event = detect("ABC", [*observations, partial], bars(signal=0), now=NOW + timedelta(seconds=30))
        self.assertEqual(row["status"], "qualified")
        self.assertAlmostEqual(row["metrics"]["move_pct"], 1.2)
        self.assertEqual(row["metrics"]["relative_volume"], 2.5)
        self.assertEqual(row["metrics"]["volume_15m"], 7500)
        self.assertEqual(event["direction"], "up")
        self.assertEqual(event["window_start"], (NOW - timedelta(minutes=15)).isoformat())
        self.assertEqual(event["window_end"], NOW.isoformat())
        self.assertEqual(row["metrics"]["latest_bar_completed_at"], event["window_end"])
        self.assertIn("breaks_baseline_high", event["tags"])
        self.assertEqual(event["key"], f"intraday:ABC:{NOW.isoformat()}")
        falling, other = detect("ABC", bars(signal=-1.2), bars(signal=0), now=NOW)
        self.assertEqual(falling["status"], "qualified")
        self.assertIn("breaks_baseline_low", other["tags"])

    def test_rejects_missing_stale_interpolated_nonregular_and_duplicate_bars(self):
        invalid_latest = (
            bars()[:-1],
            [*bars()[:-1], {**bars()[-1], "interpolated": True}],
            [*bars()[:-1], {**bars()[-1], "session": "post"}],
            [*bars()[:-1], {**bars()[-1], "high_price": "NaN"}],
            [*bars(), bars()[-1]],
        )
        for observations in invalid_latest:
            with self.subTest(observations=observations[-1]):
                row, event = detect("ABC", observations, bars(signal=0), now=NOW)
                self.assertEqual(row["reason"], "latest_completed_bar_unavailable")
                self.assertIsNone(event)
        row, event = detect("ABC", [*bars()[:3], *bars()[4:]], bars(signal=0), now=NOW)
        self.assertEqual(row["reason"], "missing_interpolated_or_invalid_bar")
        self.assertIsNone(event)
        row, event = detect("ABC", bars(), bars(signal=0)[:-1], now=NOW)
        self.assertEqual(row["reason"], "benchmark_latest_completed_bar_unavailable")
        self.assertIsNone(event)

    def test_requires_stock_specific_move_volume_and_recent_volatility(self):
        for observed, benchmark, failure in (
            (bars(signal=0.1), bars(signal=0), "absolute_move_below_floor"),
            (bars(), bars(signal=1.1), "spy_relative_move_below_floor"),
            (bars(), bars(signal=1.8), "spy_relative_move_below_floor"),
            (bars(signal_volume=1100), bars(signal=0), "relative_volume_below_floor"),
        ):
            with self.subTest(failure=failure):
                row, event = detect("ABC", observed, benchmark, now=NOW)
                self.assertEqual(row["status"], "clear")
                self.assertIn(failure, row["failed_criteria"])
                self.assertIsNone(event)
        volatile = [{**row, "close_price": "101", "high_price": "101.1"} for row in bars()[:6]]
        row, event = detect("ABC", [*volatile, *bars()[6:]], bars(signal=0), now=NOW)
        self.assertIn("recent_volatility_multiple_below_floor", row["failed_criteria"])
        self.assertIsNone(event)

    def test_off_hours_holidays_close_and_warmup(self):
        broker = Broker()
        for when, reason in (
            ("2026-11-17T14:29:59+00:00", "outside_regular_session"),
            ("2026-11-17T14:34:59+00:00", "no_completed_regular_bar"),
            ("2026-11-17T21:00:01+00:00", "outside_regular_session"),
            ("2026-11-26T16:00:00+00:00", "outside_regular_session"),
            ("2026-11-27T18:05:00+00:00", "outside_regular_session"),
        ):
            with self.subTest(when=when):
                report = collect(broker, ["ABC"], now=when)
                self.assertEqual(report["records"][0]["reason"], reason)
                self.assertEqual(report["bars"], [])
        self.assertEqual(broker.requests, [])
        close = datetime.fromisoformat("2026-11-27T18:00:00+00:00")
        first = close - 9 * BAR_INTERVAL
        row, event = detect("ABC", bars(first), bars(first, signal=0), now=close)
        self.assertEqual(row["status"], "qualified")
        self.assertEqual(event["window_end"], close.isoformat())

    def test_opening_bars_are_stored_before_detector_ready(self):
        broker = Broker()
        report = collect(broker, ["ABC"], now="2026-11-17T14:35:08+00:00")
        self.assertEqual(report["coverage"]["broker_calls"], 2)
        self.assertEqual(report["records"][0]["reason"], "too_early_for_matched_baseline")
        self.assertEqual(report["events"], [])
        self.assertEqual([b["ticker"] for b in report["bars"]], ["SPY", "ABC"])
        self.assertEqual(report["bars"][0]["start_at"], "2026-11-17T14:30:00+00:00")
        self.assertEqual(report["bars"][0]["completed_at"], "2026-11-17T14:35:00+00:00")

    def test_missing_benchmark_still_fetches_market_tape(self):
        broker = Broker({"SPY": bars(signal=0)[:-1]})
        report = collect(broker, ["ABC", "DEF"], now=NOW)
        self.assertEqual(report["coverage"]["broker_calls"], 2)
        self.assertEqual(report["coverage"]["unavailable"], 2)
        self.assertEqual(report["records"][0]["reason"], "benchmark_latest_completed_bar_unavailable")
        self.assertEqual(len(report["bars"]), 26)
        self.assertEqual(report["events"], [])

    def test_batches_and_preserves_valid_bars_for_unavailable_symbols(self):
        ticker_with_gap = "X00"
        broker = Broker({ticker_with_gap: [*bars()[:7], *bars()[8:]], "X01": []})
        symbols = [f"X{index:02d}" for index in range(22)]
        report = collect(broker, [*symbols, "SPY", "X00"], now=NOW)
        self.assertEqual([len(params["symbols"]) for _, params in broker.requests], [1, 10, 10, 2])
        self.assertEqual(broker.requests[0][1]["symbols"], ["SPY"])
        for tool, params in broker.requests:
            self.assertEqual(tool, "get_equity_historicals")
            self.assertEqual(params["start_time"], FIRST.isoformat())
            self.assertEqual(params["end_time"], NOW.isoformat())
            self.assertEqual(params["interval"], "5minute")
            self.assertEqual(params["bounds"], "regular")
            self.assertEqual(params["adjustment_type"], "split")
        self.assertEqual(report["coverage"],
                         {"requested": 22, "broker_calls": 4, "qualified": 20, "clear": 0,
                          "unavailable": 2, "not_attempted": 0})
        retained = [bar for bar in report["bars"] if bar["ticker"] == ticker_with_gap]
        self.assertEqual(len(retained), 8)
        self.assertEqual(retained[-1]["completed_at"], NOW.isoformat())
        self.assertEqual(set(retained[-1]), {"ticker", "start_at", "completed_at", "open", "close",
                                            "high", "low", "volume", "session", "market_session", "trading_day"})
        self.assertEqual(retained[-1]["market_session"], "regular")
        self.assertEqual([row["symbol"] for row in report["records"]], symbols)

    def test_deadline_and_broker_backpressure_preserve_coverage(self):
        names = [f"X{index:02d}" for index in range(31)]
        broker = Broker()
        with patch("robinhood_review.intraday_data.monotonic", side_effect=[2, 3, 9]):
            report = collect(broker, names, now=NOW, deadline=10)
        self.assertEqual(report["coverage"]["qualified"], 10)
        self.assertEqual(report["coverage"]["not_attempted"], 21)
        self.assertEqual(report["records"][-1]["reason"], "discovery_deadline")
        broker = Broker(failing=(2, 3))
        report = collect(broker, names, now=NOW)
        self.assertEqual(report["coverage"]["unavailable"], 20)
        self.assertEqual(report["coverage"]["not_attempted"], 11)
        self.assertEqual(report["records"][-1]["reason"], "official_broker_backpressure")
        self.assertEqual(report["errors"], [{"reason": "official_history_request_failed", "symbols": 10}] * 2)

    def test_balanced_rotation_and_expired_roster(self):
        roster = [f"T{index:03d}" for index in range(503)]
        priority = ["WATCH", "T001", "watch", "SPY"]
        slots = [rotation_symbols(roster, NOW + index * BAR_INTERVAL, priority=priority) for index in range(6)]
        self.assertEqual({slot["cohort_count"] for slot in slots}, {6})
        self.assertEqual(sorted(len(slot["cohort"]) for slot in slots), [83, 84, 84, 84, 84, 84])
        self.assertEqual(sorted(symbol for slot in slots for symbol in slot["cohort"]), roster)
        for slot in slots:
            self.assertEqual(slot["symbols"][:2], ["WATCH", "T001"])
            self.assertEqual(len(set(slot["symbols"])), len(slot["symbols"]))
        expired = rotation_symbols(SimpleNamespace(symbols=roster, expired=True), NOW, priority=priority)
        self.assertEqual(expired["symbols"], ["WATCH", "T001"])
        self.assertEqual(expired["cohort_count"], 0)
        regular_enabled = rotation_symbols(roster, NOW, priority=priority, extended=True)
        self.assertEqual(regular_enabled, slots[0])
        after_hours = datetime.fromisoformat("2026-11-17T16:45:00-05:00")
        self.assertEqual(rotation_symbols(roster, after_hours)["symbols"], [])
        self.assertTrue(rotation_symbols(roster, after_hours, extended=True)["symbols"])

    def test_overnight_uses_observed_tags_and_opt_in_thresholds(self):
        now = datetime.fromisoformat("2026-11-17T20:45:00-05:00")
        first = now - 9 * BAR_INTERVAL
        spy = bars(first, session="overnight", signal=0)
        stock = bars(first, session="overnight")
        broker = Broker({"ABC": stock, "SPY": spy})
        default = collect(broker, ["ABC"], now=now)
        self.assertEqual(default["coverage"]["broker_calls"], 0)
        report = collect(broker, ["ABC"], now=now, extended=True)
        self.assertEqual(report["market_session"], "overnight")
        self.assertEqual(report["trading_day"], "2026-11-18")
        self.assertEqual(report["provider_session"], "overnight")
        self.assertEqual({args["bounds"] for _, args in broker.requests}, {"24_5"})
        self.assertEqual(len(report["bars"]), 18)
        self.assertTrue(report["events"][0]["research_only"])
        stronger = collect(broker, ["ABC"], now=now, extended=True,
                           thresholds={"min_move_pct": 1.5, "min_relative_volume": 3})
        self.assertEqual(stronger["criteria"]["minimum_absolute_move_pct"], 1.5)
        self.assertEqual(stronger["records"][0]["failed_criteria"],
                         ["absolute_move_below_floor", "relative_volume_below_floor"])
        self.assertEqual(stronger["events"], [])
        with self.assertRaises(ValueError):
            collect(broker, ["ABC"], now=now, thresholds={"min_volatility_multiple": float("nan")})

    def test_ten_minute_rotation_covers_each_cohort_and_archives_an_hour(self):
        start = datetime.fromisoformat("2026-11-17T20:00:00-05:00")
        roster = [f"T{index:03d}" for index in range(503)]
        slots = [rotation_symbols(roster, start + timedelta(minutes=10 * index), extended=True)
                 for index in range(1, 7)]
        self.assertEqual({slot["cohort_index"] for slot in slots}, set(range(6)))
        self.assertEqual(sorted(symbol for slot in slots for symbol in slot["cohort"]), roster)
        lead = bars(start, session="overnight")[:3]
        now = start + timedelta(hours=1)
        tail = now - 9 * BAR_INTERVAL
        broker = Broker({"ABC": [*lead, *bars(tail, session="overnight")],
                         "SPY": bars(tail, session="overnight", signal=0)})
        report = collect(broker, ["ABC"], now=now, extended=True)
        self.assertEqual(datetime.fromisoformat(report["window_start"]), start)
        self.assertEqual(len(report["bars"]), 21)
        self.assertEqual(report["records"][0]["status"], "qualified")

    def test_early_premarket_keeps_wire_label_and_resets_baseline(self):
        now = datetime.fromisoformat("2026-11-18T04:05:15-05:00")
        first = datetime.fromisoformat("2026-11-18T04:00:00-05:00")
        old = bars(first - 9 * BAR_INTERVAL, session="overnight")
        current = bars(first, session="pre")[:1]
        broker = Broker({"ABC": [*old, *current], "SPY": [*old, *current]})
        report = collect(broker, ["ABC"], now=now, extended=True)
        self.assertEqual(report["window_start"], "2026-11-18T09:00:00+00:00")
        self.assertEqual(report["market_session"], "overnight")
        self.assertEqual(report["provider_session"], "pre")
        self.assertEqual([bar["session"] for bar in report["bars"]], ["pre", "pre"])
        self.assertEqual(report["records"][0]["reason"], "too_early_for_matched_baseline")
        self.assertEqual(report["events"], [])
        at_change = collect(Broker(), ["ABC"], now="2026-11-18T07:00:05-05:00", extended=True)
        self.assertEqual(at_change["market_session"], "pre_market")
        self.assertEqual(at_change["coverage"]["broker_calls"], 0)

    def test_holiday_does_not_fetch_unsupported_tape(self):
        broker = Broker()
        for when in ("2026-11-25T21:00:00-05:00", "2026-11-26T03:00:00-05:00",
                     "2026-11-27T18:00:00-05:00", "2026-11-27T20:30:00-05:00"):
            report = collect(broker, ["ABC"], now=when, extended=True)
            self.assertEqual(report["records"][0]["reason"], "outside_supported_session")
        self.assertEqual(broker.requests, [])


if __name__ == "__main__":
    unittest.main()
