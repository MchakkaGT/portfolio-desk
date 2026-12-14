"""Exercise private migration entirely with synthetic records."""

import json
import os
import sqlite3
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from robinhood_review import migration
from robinhood_review.migration import export_archive, restore_archive, verify_archive, verify_restored
from robinhood_review.paper import PaperBook
from robinhood_review.paper_decisions import DecisionJournal


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.source = self.folder / "source"
        self.target = self.folder / "target"
        self.archive = self.folder / "migration.zip"
        self.source.mkdir()
        PaperBook(self.source / "paper.sqlite3").configure("30000")
        (self.source / "dashboard_cash.json").write_text('{"cash":"12.34"}', encoding="utf-8")
        (self.source / "must-not-copy.txt").write_text("not part of Portfolio Desk", encoding="utf-8")

    def test_sqlite_wal_snapshot_preserves_identifiers_and_retries_are_idempotent(self):
        decisions = DecisionJournal(self.source / "paper-decisions.sqlite3")
        saved = decisions.record("paper-fixture", "symbol:X", ticker="X", source="market", stage="analyst",
                                 disposition="rejected", reasons=[{"code": "weak_signal", "message": "Weak signal."}],
                                 policy="fixture")
        database = self.source / "portfolio-history.sqlite3"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE portfolio_snapshots(id INTEGER PRIMARY KEY, captured_at TEXT)")
            connection.execute("INSERT INTO portfolio_snapshots VALUES (42, '2026-11-13T10:00:00+00:00')")
            connection.commit()
            self.assertTrue(database.with_name(database.name + "-wal").is_file())
            manifest = export_archive(self.archive, self.source)
        expected = ["dashboard_cash.json", "paper-decisions.sqlite3", "paper.sqlite3", "portfolio-history.sqlite3"]
        self.assertEqual(sorted(manifest["files"]), expected)
        self.assertEqual(manifest["files"][database.name]["rows"], {"portfolio_snapshots": 1})
        self.assertEqual(verify_archive(self.archive), manifest)
        first = restore_archive(self.archive, self.target)
        self.assertEqual(first["installed"], expected)
        with closing(sqlite3.connect(self.target / database.name)) as connection:
            self.assertEqual(connection.execute("SELECT * FROM portfolio_snapshots").fetchall(),
                             [(42, "2026-11-13T10:00:00+00:00")])
        self.assertEqual(PaperBook(self.target / "paper.sqlite3").summary()["initial_cash"], "30000.00")
        restored, = DecisionJournal(self.target / "paper-decisions.sqlite3").for_job("paper-fixture")
        self.assertEqual((restored["id"], restored["disposition"]), (saved["id"], "rejected"))
        second = restore_archive(self.archive, self.target)
        self.assertEqual(second["installed"], [])
        self.assertEqual(second["already_present"], expected)
        self.assertEqual(verify_restored(self.archive, self.target)["verified"], expected)
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), expected)
        if os.name != "nt":
            self.assertEqual(self.archive.stat().st_mode & 0o777, 0o600)

    def test_conflict_preflight_leaves_existing_files_and_skips_all_installs(self):
        export_archive(self.archive, self.source)
        self.target.mkdir()
        conflict = self.target / "dashboard_cash.json"
        conflict.write_text('{"cash":"999.00"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Existing state differs"):
            restore_archive(self.archive, self.target)
        self.assertEqual(json.loads(conflict.read_text(encoding="utf-8")), {"cash": "999.00"})
        self.assertFalse((self.target / "paper.sqlite3").exists())

    def test_default_migration_uses_active_sqlite_and_private_caches(self):
        active = self.source / "workflow-data"
        PaperBook(active / "paper.sqlite3").configure("25000")
        with patch.multiple(migration, DEFAULT_PRIVATE=self.source, DATA_DIR=active):
            manifest = export_archive(self.archive)
        self.assertEqual(sorted(manifest["files"]), ["dashboard_cash.json", "paper.sqlite3"])

        active_target = self.target / "workflow-data"
        self.target.mkdir()
        cache = self.target / "dashboard_cash.json"
        cache.write_text('{"cash":"999.00"}', encoding="utf-8")
        with patch.multiple(migration, DEFAULT_PRIVATE=self.target, DATA_DIR=active_target):
            with self.assertRaisesRegex(ValueError, "Existing state differs"):
                restore_archive(self.archive)
            self.assertFalse((active_target / "paper.sqlite3").exists())
            cache.unlink()
            self.assertEqual(restore_archive(self.archive)["installed"], sorted(manifest["files"]))
            self.assertEqual(restore_archive(self.archive)["installed"], [])
            self.assertEqual(verify_restored(self.archive)["verified"], sorted(manifest["files"]))
        self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), {"cash": "12.34"})
        self.assertEqual(PaperBook(active_target / "paper.sqlite3").summary()["initial_cash"], "25000.00")
        self.assertFalse((self.target / "paper.sqlite3").exists())

    def test_restore_rejects_tampering_and_unexpected_paths(self):
        export_archive(self.archive, self.source)
        tampered = self.folder / "tampered.zip"
        with zipfile.ZipFile(self.archive) as existing, zipfile.ZipFile(tampered, "w") as replacement:
            for entry in existing.namelist():
                content = b'{"cash":"99.00"}' if entry == "dashboard_cash.json" else existing.read(entry)
                replacement.writestr(entry, content)
        with self.assertRaisesRegex(ValueError, "Integrity"):
            restore_archive(tampered, self.target)
        self.assertEqual(list(self.target.iterdir()), [])
        with zipfile.ZipFile(self.archive, "a") as injected:
            injected.writestr("../outside.txt", "never extract")
        with self.assertRaisesRegex(ValueError, "unexpected entry"):
            restore_archive(self.archive, self.target)
        self.assertFalse((self.folder / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
