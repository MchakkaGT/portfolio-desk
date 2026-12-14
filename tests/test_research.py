import io
import json
import os
import stat
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from robinhood_review.research import list_research, main, save_research


BRIEF = {
    "kind": "thesis",
    "ticker": " abcd ",
    "date": "2026-11-12",
    "event_date": "2026-11-17",
    "title": "Illustrative earnings brief",
    "summary": "Wait for the scheduled release.",
    "evidence": ["The issuer confirmed its report date."],
    "risks": ["Guidance could disappoint."],
    "invalidation": "A material reduction in the outlook.",
    "watch_next": ["Check margin guidance."],
    "sources": [{"label": "Investor relations", "url": "https://example.com/investors"}],
}


class ResearchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private" / "research.sqlite3"

    def test_updates_one_event_and_preserves_date_distinctions(self):
        self.assertEqual(list_research(path=self.path), [])
        self.assertFalse(self.path.exists())
        initial = save_research({**BRIEF, "key": "earnings:ABCD:2026-11-17:preview"}, path=self.path)
        revised_brief = {
            **BRIEF, "title": "Updated title", "summary": "Updated scenario.",
            "key": "earnings:ABCD:2026-11-17:preview",
        }
        revised = save_research(revised_brief, path=self.path)
        self.assertEqual(save_research(revised_brief, path=self.path), revised)
        self.assertEqual(initial["id"], revised["id"])
        self.assertEqual(revised["ticker"], "ABCD")
        self.assertNotEqual(revised["date"], revised["event_date"])
        self.assertEqual(list_research(path=self.path, ticker="abcd", kind="thesis"), [revised])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_cli_round_trip_and_filters(self):
        args = ["--db", str(self.path)]
        with patch("sys.stdin", io.StringIO(json.dumps(BRIEF))), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([*args, "add"]), 0)
        saved = json.loads(out.getvalue())
        newer = save_research({"kind": "digest", "date": "2026-11-13", "title": "Digest", "summary": "News roundup."}, path=self.path)
        self.assertEqual(list_research(path=self.path), [newer, saved])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([*args, "list", "--kind", "thesis"]), 0)
        self.assertEqual(json.loads(out.getvalue()), [saved])

    def test_enriched_brief_keeps_attributed_views_and_survives_older_updates(self):
        key = "earnings:ABCD:2026-11-17:preview"
        context = {"company_name": "Example Company", "business": "Sells equipment to manufacturers.",
                   "expectations": "Consensus expects revenue growth.", "upside": "A stronger forecast could help.",
                   "downside": "Lower margins could disappoint.", "takeaway": "Wait for new guidance."}
        source = {"label": "Independent Research", "url": "https://news.example.org/preview", "role": "independent",
                  "finding": "Positive sales outlook but lower margin estimates.", "stance": "mixed",
                  "published_on": "2026-11-11", "horizon": "This earnings release"}
        saved = save_research({**BRIEF, "key": key, "decision_context": context, "sources": [source]}, path=self.path)
        self.assertEqual(saved["decision_context"], context)
        self.assertEqual(saved["sources"], [source])
        old_writer = save_research({**BRIEF, "key": key, "summary": "A narrow earnings headline."}, path=self.path)
        self.assertEqual(old_writer, saved)
        with self.assertRaisesRegex(ValueError, "stance"):
            save_research({**BRIEF, "sources": [{**source, "stance": "guaranteed"}]}, path=self.path)

    def test_rejects_unsafe_links_and_invalid_dates_without_creating_database(self):
        for url in ("javascript:alert(1)", "https://user:pass@example.com/", "https://example.com\\evil.example/"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTPS"):
                save_research({**BRIEF, "sources": [{"label": "Example", "url": url}]}, path=self.path)
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            save_research({**BRIEF, "date": "2026-02-30"}, path=self.path)
        self.assertFalse(self.path.exists())
