import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from robinhood_review.monitor_state import main


class MonitorStateTests(unittest.TestCase):
    def test_marks_events_and_remembers_them_across_calls(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "monitor_state.sqlite3"
            args = ["--db", str(path)]
            preview = "earnings:NVDA:2026-11-17:preview"
            results = "earnings:NVDA:2026-11-17:results"

            self.assertEqual(main([*args, "seen", preview]), 1)
            self.assertFalse(path.exists())
            self.assertEqual(main([*args, "mark", preview, results, preview]), 0)
            self.assertEqual(main([*args, "mark", preview]), 0)
            self.assertEqual(main([*args, "seen", preview]), 0)
            self.assertEqual(main([*args, "seen", results]), 0)
            self.assertEqual(main([*args, "seen", "earnings:NVDA:2027-02-17:preview"]), 1)
