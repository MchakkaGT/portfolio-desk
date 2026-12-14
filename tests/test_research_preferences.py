from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from robinhood_review.dashboard import DashboardData
from robinhood_review.research import list_research, save_research, set_research_preference


BRIEF = {"kind": "digest", "key": "preference-test", "title": "Sample digest",
         "date": "2026-11-15", "summary": "Test fixture only."}


class ResearchPreferencesTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "research.sqlite3"

    def dashboard(self):
        return DashboardData(research_path=self.path, paper_reader=lambda: {},
                             history_path=self.root / "history.sqlite3", journal_path=self.root / "journal.sqlite3",
                             trade_path=self.root / "trades.json")

    def test_star_dismiss_and_restore_survive_refresh_and_source_update(self):
        data = self.dashboard()
        research_id = save_research(BRIEF, path=self.path)["id"]
        self.assertEqual(data.read()["research_preferences"], {})
        self.assertEqual(data.research_preference({"id": research_id, "starred": True}),
                         {"id": research_id, "starred": True, "dismissed": False})
        data.research_preference({"id": research_id, "dismissed": True})
        changed = save_research({**BRIEF, "summary": "Updated fixture."}, path=self.path)
        reopened = self.dashboard()
        self.assertEqual(changed["id"], research_id)
        result = reopened.read()
        self.assertEqual(result["research"], [changed])
        self.assertEqual(result["research_preferences"][str(research_id)], {"starred": True, "dismissed": True})
        restored = reopened.research_preference({"id": research_id, "dismissed": False})
        self.assertEqual(restored, {"id": research_id, "starred": True, "dismissed": False})
        reopened.research_preference({"id": research_id, "starred": False})
        self.assertEqual(reopened.read()["research_preferences"], {})
        self.assertEqual(list_research(path=self.path), [changed])

    def test_rejects_invalid_preference_or_unknown_brief(self):
        with self.assertRaisesRegex(ValueError, "unavailable"):
            set_research_preference(1, "starred", True, path=self.path)
        self.assertFalse(self.path.exists())
        item = save_research(BRIEF, path=self.path)
        for payload in ({"id": item["id"], "starred": True, "dismissed": True},
                        {"id": item["id"], "starred": 1},
                        {"id": item["id"], "delete": True},
                        {"id": item["id"] + 1, "dismissed": True}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.dashboard().research_preference(payload)
