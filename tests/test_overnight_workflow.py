import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from robinhood_review.intraday_store import IntradayStore
from robinhood_review.job_workflows import RESEARCH_USAGE_LIMIT, WorkflowError, _budgeted_analysis, run_workflow
from robinhood_review.market_sessions import market_window
from robinhood_review.overnight import settings
from robinhood_review.paper_decisions import DecisionJournal


def et(value):
    return datetime.fromisoformat(f"{value}-05:00")


class OvernightWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_market_windows_follow_the_operational_trading_day(self):
        sunday = market_window(et("2026-11-22T20:00:00"))
        monday = market_window(et("2026-11-23T04:15:00"))
        self.assertEqual(sunday, monday)
        self.assertEqual((sunday.name, str(sunday.trading_day)), ("overnight", "2026-11-23"))
        self.assertEqual(market_window(et("2026-11-23T07:00:00")).name, "pre_market")
        self.assertEqual(market_window(et("2026-11-23T09:30:00")).name, "regular")
        self.assertEqual(market_window(et("2026-11-23T16:00:00")).name, "after_hours")
        self.assertIsNone(market_window(et("2026-11-25T20:30:00")))
        self.assertIsNone(market_window(et("2026-11-26T08:00:00")))
        self.assertEqual(market_window(et("2026-11-26T20:00:00")).name, "overnight")
        self.assertEqual(market_window(et("2026-11-27T13:00:00")).end, et("2026-11-27T17:00:00"))
        self.assertIsNone(market_window(et("2026-11-27T17:00:00")))
        self.assertIsNone(market_window(et("2026-11-28T01:00:00")))

    def test_checkpoint_reports_only_persisted_point_in_time_observations(self):
        due = et("2026-11-18T01:00:00")
        sub = due - timedelta(minutes=4)
        archive = IntradayStore(self.root / "intraday.sqlite3", clock=lambda: sub)
        archive.record("before-checkpoint", [{
            "ticker": "SPY", "start_at": "2026-11-18T05:45:00+00:00", "open": 100,
            "high": 103, "low": 99, "close": 102, "volume": 1000, "session": "overnight",
        }], requested_symbols=["SPY"], extended=True)
        later = IntradayStore(archive.path, clock=lambda: due + timedelta(minutes=5))
        later.record("late-history", [{
            "ticker": "SPY", "start_at": "2026-11-18T05:50:00+00:00", "open": 102,
            "high": 120, "low": 101, "close": 119, "volume": 2000, "session": "overnight",
        }], requested_symbols=["SPY"], extended=True)
        journal = DecisionJournal(self.root / "paper-decisions.sqlite3", clock=lambda: sub)
        journal.record("probe-before", "tape-x", ticker="XYZ", source="intraday_trigger", stage="intraday_detection",
                       policy="fixture", disposition="skipped", reasons=[{"code": "usage_backoff", "message": "Deferred"}],
                       evidence={"trigger": {"reason": "unusual_tape", "observed_at": sub.isoformat()}})
        queue = Mock()
        queue.deferred_signals.return_value = [{"ticker": "XYZ"}]
        forbidden = Mock(side_effect=AssertionError("Checkpoint must use local observations."))
        output = run_workflow(queue, {"id": "overnight_checkpoint-fixture", "workflow": "overnight_checkpoint",
                                       "scheduled": due.isoformat()}, self.root, connect=forbidden, analyze=forbidden)
        self.assertEqual((output["probes_with_data"], output["spy_observed_bars"], output["spy_observed_move_pct"]), (1, 1, 2))
        self.assertEqual(output["model_calls"], 0)
        self.assertEqual(output["next_review_tickers"], ["XYZ"])
        forbidden.assert_not_called()

    def test_optional_research_defers_and_does_not_call_model_on_budget_exhaustion(self):
        queue, analyze = Mock(), Mock()
        job = {"id": "paper-event-fixture", "workflow": "paper_event"}
        trigger = {"ticker": "XYZ", "reason": "unusual_tape"}
        queue.event_for.return_value = trigger
        queue.reserve_analysis.return_value = {"allowed": False, "status": "optional_budget"}
        guarded = _budgeted_analysis(queue, job, self.root, analyze)
        with self.assertRaisesRegex(WorkflowError, "optional_budget"):
            guarded("paper", ["XYZ"], {})
        analyze.assert_not_called()
        queue.defer_signal.assert_called_once_with(job, trigger, "optional_budget")
        queue.reserve_analysis.assert_called_once_with(job, limits={"total": 6, "optional": 2, "window_seconds": 18000})
        queue.defer_signal.reset_mock()
        queue.reserve_analysis.return_value = {"allowed": True, "status": "reserved"}
        analyze.side_effect = WorkflowError(RESEARCH_USAGE_LIMIT)
        with self.assertRaisesRegex(WorkflowError, "usage limit"):
            guarded("paper", ["XYZ"], {})
        queue.defer_signal.assert_called_once_with(job, trigger, "usage_backoff")

    def test_settings_can_tighten_thresholds_and_prevent_optional_calls(self):
        config = self.root / "intraday-settings.json"
        config.write_text(json.dumps({"extended_thresholds": {"min_move_pct": 1.8},
                                      "research_budget": {"total": 3, "optional": 0}, "cooldown_minutes": 90}))
        result = settings(self.root)
        self.assertEqual(result["thresholds"]["min_move_pct"], 1.8)
        self.assertEqual(result["budget"]["optional"], 0)
        self.assertEqual(result["cooldown_minutes"], 90)
        config.write_text('{"research_budget":{"total":2,"optional":2}}')
        with self.assertRaises(ValueError):
            settings(self.root)


if __name__ == "__main__":
    unittest.main()
