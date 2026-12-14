from hashlib import sha256
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from scripts.verify_paper_pipeline import fingerprint


class PipelineVerifierTests(unittest.TestCase):
    def test_committed_wal_records_change_the_logical_fingerprint(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "isolated.sqlite3"
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE evidence (value TEXT)")
                writer.commit()
                first = fingerprint(path)
                main = sha256(path.read_bytes()).hexdigest()
                writer.execute("INSERT INTO evidence VALUES ('new committed observation')")
                writer.commit()
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), main)
                self.assertNotEqual(fingerprint(path), first)
