import copy
import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from robinhood_review.codex_mcp import CodexMcpError
from robinhood_review.intraday_store import IntradayStore
from robinhood_review.investment_evidence import enrich, intraday_context, news_context, public_context
from robinhood_review.market_sessions import EASTERN, regular_close
from robinhood_review.option_research import earnings_options_context
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_pipeline import RunJournal
from robinhood_review.paper_policy import ANALYSIS_VERSION, swing_scenarios


NOW = datetime.fromisoformat("2026-11-17T10:30:00-05:00")


def daily_history(count=190):
    days = []
    day = date(2026, 11, 16)
    while len(days) < count:
        if regular_close(day):
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    price = benchmark = 100
    rows = []
    for i, day in enumerate(days):
        price *= 1.008 if i % 7 < 4 else .994
        benchmark *= 1.002 if i % 6 < 4 else .999
        rows.append({"date": day.isoformat(), "close": price, "benchmark_close": benchmark})
    return rows


class OfficialFeed:
    timeout = .1

    def __init__(self):
        self.history = daily_history()
        self.calls = []

    def call(self, tool, params):
        self.calls.append((tool, params))
        if tool == "get_equity_historicals":
            result = []
            for symbol in params["symbols"]:
                bars = []
                for row in self.history:
                    close = row["benchmark_close"] if symbol == "SPY" else row["close"]
                    bars.append({"begins_at": row["date"] + "T00:00:00Z", "session": "reg",
                                 "open_price": str(close), "high_price": str(close * 1.01),
                                 "low_price": str(close * .99), "close_price": str(close), "volume": 100000})
                # The endpoint may return a newer daily label. Enrichment must
                # wait for its actual completion before using its contents.
                bars.append({"begins_at": "2026-11-17T00:00:00Z", "session": "reg", "open_price": "1",
                             "high_price": "100000", "low_price": "1", "close_price": "100000", "volume": 100000})
                result.append({"symbol": symbol, "bars": bars})
            return {"results": result}
        if tool == "get_financials":
            rows = []
            for year, quarter, end in [(2026, 3, "2026-09-30"), (2026, 2, "2026-06-30"),
                                       (2026, 1, "2026-03-31"), (2025, 4, "2025-12-31"),
                                       (2025, 3, "2025-09-30")]:
                revenue = 800000000 if year == 2025 and quarter == 3 else 1000000000
                rows.append({"fiscal_year": year, "fiscal_quarter": quarter, "period_end_date": end,
                             "revenue": revenue, "net_income": revenue * .15, "gross_profit": revenue * .45})
            rows.append({"fiscal_year": 2026, "fiscal_quarter": 4, "period_end_date": "2026-12-31", "revenue": 9000000000})
            return {"results": [{"symbol": symbol, "financials": rows} for symbol in params["symbols"]]}
        if tool == "get_equity_analyst_ratings":
            ratings = {"updated_at": (NOW - timedelta(days=1)).isoformat(), "num_buy_ratings": 5,
                       "num_hold_ratings": 3, "num_sell_ratings": 1, "mean_price_target": 150}
            return {"results": [{"symbol": symbol, "ratings": ratings} for symbol in params["symbols"]]}
        raise AssertionError(tool)


class InvestmentEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.job = {"id": "paper-20261117T153000Z", "workflow": "paper", "attempt": 1}
        self.queue = Mock()
        self.journal = DecisionJournal(self.root / "paper-decisions.sqlite3", check=self.queue.check,
                                       clock=lambda: NOW)
        self.run = RunJournal(self.journal, self.job)
        self.feed = OfficialFeed()
        history = self.feed.history[-80:]
        scenarios, n = swing_scenarios(history)
        self.rows = {"ABC": {"history": history, "scenarios": scenarios, "scenario_count": n,
                             "fundamentals": {"sector": "Technology", "market_cap_usd": 10000000000}}}
        self.book = SimpleNamespace(summary=lambda: {"open_positions": [], "equity": "30000"})

    def test_enrichment_is_durable_before_reasoning_and_preserves_execution_scenarios(self):
        before = copy.deepcopy(self.rows["ABC"])
        result = enrich(self.queue, self.job, self.root, self.feed, self.rows, self.book, self.run,
                        now=NOW, deadline=monotonic() + 10, briefs=[])
        evidence = self.rows["ABC"]["investment_evidence"]
        self.assertEqual(result["mode"], "shadow_comparison")
        self.assertEqual(evidence["version"], ANALYSIS_VERSION)
        self.assertEqual(evidence["signal"]["history_sessions"], len(self.feed.history))
        self.assertEqual(datetime.fromisoformat(evidence["signal"]["last_completed_at"]).date(), date(2026, 11, 16))
        self.assertEqual(evidence["financial"]["latest_period_end"], "2026-09-30")
        self.assertEqual(evidence["financial"]["revenue_yoy_pct"], 25)
        self.assertFalse(evidence["financial"]["historical_backtest_eligible"])
        self.assertEqual(self.rows["ABC"]["scenarios"], before["scenarios"])
        self.assertEqual(self.rows["ABC"]["history"], before["history"])
        self.assertEqual(evidence["baseline"]["samples"], before["scenario_count"])
        reopened = DecisionJournal(self.journal.path, clock=lambda: NOW)
        records = reopened.for_job(self.job["id"])
        self.assertEqual({row["stage"] for row in records}, {"quantitative_evidence", "shadow_signal_evaluation"})
        saved = next(row for row in records if row["stage"] == "quantitative_evidence")
        self.assertEqual(saved["evidence"], evidence)
        self.queue.check.assert_called()
        self.assertLess(len(json.dumps(saved["evidence"]).encode()), 24000)
        calls = [params["symbols"] for tool, params in self.feed.calls if tool == "get_equity_historicals"]
        self.assertTrue(all(len(symbols) <= 10 for symbols in calls))

    def test_deadline_leaves_missing_financials_unknown_and_uses_available_history(self):
        result = enrich(self.queue, self.job, self.root, self.feed, self.rows, self.book, self.run,
                        now=NOW, deadline=monotonic() - 1, briefs=[])
        evidence = self.rows["ABC"]["investment_evidence"]
        self.assertEqual(self.feed.calls, [])
        self.assertEqual(result["daily_history_symbols"], 0)
        self.assertEqual(evidence["signal"]["history_sessions"], 80)
        self.assertIn("reported_financials_unavailable", evidence["financial"]["flags"])
        self.assertIsNone(evidence["financial"]["ttm_revenue"])
        self.assertIsNone(evidence["portfolio"]["after"]["daily_volatility_pct"])

    def test_earnings_comparison_keeps_the_actual_event_scenario_baseline(self):
        self.rows["ABC"].update(trade_kind="earnings", earnings_analysis={"earnings_history": {
            "events": [{"reaction_pct": value} for value in (-5, -1, 2, 4)]}})
        enrich(self.queue, self.job, self.root, self.feed, self.rows, self.book, self.run,
               now=NOW, deadline=monotonic() + 10, briefs=[])
        evidence = self.rows["ABC"]["investment_evidence"]
        self.assertEqual(evidence["baseline"]["samples"], 4)
        self.assertEqual(evidence["baseline"]["weighted_gross_move_pct"], 0)
        self.assertEqual(evidence["baseline"]["scenario_source"], "unchanged historical earnings reactions")
        self.assertIn("earnings-event", evidence["signal"]["event_horizon_limitation"])

    def test_option_provider_timeout_is_durable_without_blocking_stock_evidence(self):
        self.rows["ABC"].update(trade_kind="earnings", allowed_strategies=["shares", "call", "put", "pass"],
                                window={"exit_after": "2026-11-18T10:30:00-05:00"},
                                earnings_analysis={"earnings_history": {"events": [{"reaction_pct": 2}]}})
        baseline = copy.deepcopy(self.rows["ABC"]["scenarios"])
        original = self.feed.call
        def call(tool, params):
            if tool == "get_equity_quotes":
                self.feed.calls.append((tool, params))
                raise CodexMcpError("Codex MCP timed out in fixture.")
            return original(tool, params)
        self.feed.call = call
        def observed_options(*args, **kwargs):
            return earnings_options_context(*args, clock=lambda: NOW, **kwargs)
        with patch("robinhood_review.investment_evidence.earnings_options_context", side_effect=observed_options):
            enrich(self.queue, self.job, self.root, self.feed, self.rows, self.book, self.run,
                   now=NOW, deadline=monotonic() + 60, briefs=[])
        evidence = self.rows["ABC"]["investment_evidence"]
        self.assertEqual(evidence["options"]["reason"], "option_read_timeout")
        self.assertEqual(evidence["financial"]["revenue_yoy_pct"], 25)
        self.assertGreater(evidence["signal"]["history_sessions"], 80)
        self.assertEqual(self.rows["ABC"]["scenarios"], baseline)
        calls = [tool for tool, _ in self.feed.calls]
        self.assertGreater(calls.index("get_equity_quotes"), calls.index("get_financials"))
        self.assertGreater(calls.index("get_equity_quotes"), calls.index("get_equity_analyst_ratings"))
        records = DecisionJournal(self.journal.path, clock=lambda: NOW).for_job(self.job["id"])
        saved = next(row for row in records if row["stage"] == "quantitative_evidence")
        self.assertEqual(saved["evidence"]["options"], evidence["options"])
        self.assertEqual(public_context(evidence)["options"], evidence["options"])

    def test_public_context_removes_virtual_values_and_other_position_identities(self):
        self.book = SimpleNamespace(summary=lambda: {"open_positions": [
            {"instrument": {"symbol": "HELDX", "kind": "stock"}, "market_value": "400", "entry_cost": "380"}],
            "equity": "30000"})
        enrich(self.queue, self.job, self.root, self.feed, self.rows, self.book, self.run,
               now=NOW, deadline=monotonic() + 10, briefs=[])
        raw = self.rows["ABC"]["investment_evidence"]
        public = public_context(raw)
        self.assertNotIn("exposure", public["portfolio"])
        self.assertNotIn("correlations", public["portfolio"])
        self.assertNotIn("HELDX", json.dumps(public))
        self.assertIn("HELDX", raw["portfolio"]["exposure"]["position_values"])
        self.assertIn("marginal_daily_volatility_pp", public["portfolio"])

    def test_intraday_and_news_context_only_use_information_known_at_cutoff(self):
        archive = IntradayStore(self.root / "intraday.sqlite3", clock=lambda: NOW)
        start = NOW - timedelta(minutes=15)
        bars = [{"ticker": "ABC", "start_at": (start + timedelta(minutes=5 * i)).isoformat(),
                 "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": 100 + i}
                for i in range(3)]
        archive.record("observed-before-cutoff", bars, requested_symbols=["ABC"])
        later = IntradayStore(archive.path, clock=lambda: NOW + timedelta(minutes=10))
        later.record("known-later", [{**bars[-1], "start_at": NOW.isoformat(), "high": 130,
                                      "close": 120}], requested_symbols=["ABC"])
        current = intraday_context(archive, "ABC", NOW)
        self.assertEqual(current["status"], "observed")
        self.assertEqual(current["bars"], 3)
        self.assertEqual(current["freshness"], "recent")
        self.assertEqual(current["age_seconds"], 0)
        self.assertAlmostEqual(current["return_15m_pct"], 3)
        delayed = intraday_context(archive, "ABC", NOW + timedelta(minutes=19))
        self.assertEqual(delayed["freshness"], "delayed")
        self.assertEqual(delayed["age_seconds"], 840)
        self.assertEqual(intraday_context(archive, "ABC", NOW + timedelta(hours=1))["status"], "stale")
        briefs = [{"ticker": "ABC", "kind": "news", "event_date": "2026-11-17", "title": "Known event",
                   "saved_at": (NOW - timedelta(minutes=1)).isoformat(),
                   "sources": [{"role": "independent", "url": "https://publisher.example/news", "stance": "mixed"}]},
                  {"ticker": "ABC", "kind": "news", "event_date": "2026-11-17", "title": "Unknown at cutoff",
                   "saved_at": (NOW + timedelta(minutes=1)).isoformat(),
                   "sources": [{"role": "independent", "url": "https://future.example/news", "stance": "bullish"}]}]
        news = news_context(briefs, "ABC", NOW)
        self.assertEqual(news["independent_publishers"], 1)
        self.assertEqual(news["known_briefs"][0]["title"], "Known event")
        self.assertEqual(news["source_stance_counts"], {"mixed": 1})


if __name__ == "__main__":
    unittest.main()
