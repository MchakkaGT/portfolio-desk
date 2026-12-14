import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from itertools import repeat
from pathlib import Path

from robinhood_review.intraday_store import IntradayStore, MAX_BATCH_BARS, MAX_BATCH_SYMBOLS


def bar(ticker="XYZ", start="2026-11-27T12:55:00-05:00", **values):
    return {"ticker": ticker, "start_at": start, "open": "100", "high": "102",
            "low": "99", "close": "101", "volume": 125, **values}


class IntradayStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "intraday.sqlite3"
        self.now = datetime.fromisoformat("2026-11-27T13:10:00-05:00")
        self.store = IntradayStore(self.path, clock=lambda: self.now)

    def test_commits_completed_early_close_observation_and_missing_coverage(self):
        receipt = self.store.record("probe-job", [
            bar(completed_at="2026-11-27T13:00:00-05:00", ignored_account_metadata="never persist"),
            bar("AAA", start="2026-11-27T13:00:00-05:00"),
            bar("BBB", interpolated=True),
            bar("CCC", start="2026-11-27T09:32:00-05:00"),
            bar("DDD", start="2026-11-27T12:55:00-05:00", completed_at="2026-11-27T13:01:00-05:00"),
            bar("EEE", start="2026-11-27T12:55:00-05:00", observed_at="2026-11-27T12:59:00-05:00"),
            bar("FFF", low="1000"),
        ], requested_symbols=["XYZ", "AAA", "BBB", "CCC", "DDD", "EEE", "FFF"])
        self.assertEqual(receipt["inserted"], 1)
        self.assertEqual(receipt["missing_symbols"], ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"])
        self.assertEqual(receipt["rejections"], {"incomplete_bar": 1, "interpolated": 1, "invalid_ohlcv": 1,
                                                "misaligned_bar": 2, "outside_regular_session": 1})
        stored, = self.store.bars("XYZ")
        self.assertEqual(stored["start_at"], "2026-11-27T17:55:00.000000+00:00")
        self.assertEqual(stored["completed_at"], "2026-11-27T18:00:00.000000+00:00")
        self.assertEqual(stored["recorded_at"], "2026-11-27T18:10:00.000000+00:00")
        self.assertEqual(stored["source"], "robinhood")
        self.assertNotIn("ignored_account_metadata", stored)
        status = self.store.status(limit=0)
        self.assertEqual(status["bar_count"], 1)
        self.assertEqual(status["last_coverage"]["missing_symbols"], receipt["missing_symbols"])
        self.assertEqual(status["recent_coverage"], [])
        self.assertGreater(status["database_bytes"], 0)

    def test_first_observation_immutable_across_retry_and_provider_correction(self):
        first = self.store.record("probe-job", [bar()], requested_symbols=["XYZ"])
        reopened = IntradayStore(self.path, clock=lambda: self.now)
        retry = reopened.record("probe-job", [bar(close="101.5")], requested_symbols=["XYZ"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["batch_id"], first["batch_id"])
        correction = reopened.record("next-job", [bar(close="101.5")], requested_symbols=["XYZ"])
        self.assertEqual(correction["conflict"], 1)
        self.assertEqual(reopened.bars("XYZ")[0]["close"], "101")
        self.assertEqual(len(reopened.coverage("probe-job")), 1)
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("DELETE FROM intraday_bars")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                db.execute("INSERT OR REPLACE INTO intraday_bars SELECT * FROM intraday_bars")

    def test_concurrent_batches_store_one_bar_and_independent_receipts(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            receipts = list(pool.map(lambda i: self.store.record(f"job-{i}", [bar(close="101.00")]), range(12)))
        self.assertEqual(sum(row["inserted"] for row in receipts), 1)
        self.assertEqual(sum(row["duplicate"] for row in receipts), 11)
        self.assertEqual(self.store.status()["request_count"], 12)

    def test_lease_loss_after_bar_insert_rolls_back_bar_and_receipt(self):
        self.store.record("first", [], requested_symbols=["XYZ"])
        checks = 0

        def check():
            nonlocal checks
            checks += 1
            if checks == 4:
                raise RuntimeError("lease invalid during transaction")

        guarded = IntradayStore(self.path, check=check, clock=lambda: self.now)
        with self.assertRaisesRegex(RuntimeError, "lease invalid"):
            guarded.record("interrupted", [bar()], requested_symbols=["XYZ"])
        reopened = IntradayStore(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.status()["bar_count"], 0)
        self.assertEqual(reopened.coverage("interrupted"), [])
        self.assertEqual(reopened.record("interrupted", [bar()], requested_symbols=["XYZ"])["inserted"], 1)

    def test_read_known_at_does_not_return_later_backfill(self):
        cutoff = self.now
        self.store.record("first", [bar(start="2026-11-27T12:50:00-05:00")])
        self.now += timedelta(days=2)
        self.store.record("backfill", [bar()])
        self.assertEqual(len(self.store.bars("XYZ", known_at=cutoff)), 1)
        self.assertEqual(len(self.store.bars("XYZ")), 2)
        values = self.store.bars("XYZ", start="2026-11-27T12:55:00-05:00", end="2026-11-27T13:00:00-05:00")
        self.assertEqual([row["job_id"] for row in values], ["backfill"])

    def test_bounded_receipts_and_read_without_creating_db(self):
        self.assertEqual(self.store.status()["bar_count"], 0)
        self.assertEqual(self.store.bars("XYZ"), [])
        self.assertFalse(self.path.exists())
        with self.assertRaisesRegex(ValueError, "at most"):
            self.store.record("oversized", repeat(bar(), MAX_BATCH_BARS + 1))
        with self.assertRaisesRegex(ValueError, "at most"):
            self.store.record("oversized", [], requested_symbols=[f"ABC{i}" for i in range(MAX_BATCH_SYMBOLS + 1)])
        self.assertFalse(self.path.exists())
        symbols = [f"ABC{i}" for i in range(MAX_BATCH_SYMBOLS)]
        receipt = self.store.record("complete-request", [], requested_symbols=symbols, batch_id="universe")
        self.assertEqual(len(receipt["missing_symbols"]), MAX_BATCH_SYMBOLS)
        with self.assertRaisesRegex(ValueError, "different request"):
            self.store.record("complete-request", [], requested_symbols=["XYZ"], batch_id="universe")

    def test_session_metadata_migrates_without_rewriting_legacy_observations(self):
        legacy = self.store.record("legacy", [bar()])
        with closing(sqlite3.connect(self.path)) as db, db:
            for field in ("market_session", "provider_session", "trading_day"):
                db.execute(f"ALTER TABLE intraday_bars DROP COLUMN {field}")
        stored, = self.store.bars("XYZ")
        self.assertEqual(stored["provider_session"], "reg")
        self.assertEqual(stored["market_session"], "regular")
        self.assertEqual(stored["trading_day"], "2026-11-27")
        self.now = datetime.fromisoformat("2026-11-29T20:20:00-05:00")
        rows = [
            bar(start="2026-11-29T20:10:00-05:00", session="overnight",
                market_session="overnight", trading_day="2026-11-30"),
            bar("WRONG", start="2026-11-29T20:10:00-05:00", session="post"),
            bar("UNKNOWN", start="2026-11-29T20:10:00-05:00"),
        ]
        self.assertEqual(self.store.record("regular-only", rows)["valid"], 0)
        receipt = self.store.record("extended", rows, extended=True)
        self.assertEqual(receipt["inserted"], 1)
        self.assertEqual(receipt["rejections"], {"invalid_session_provenance": 2})
        restored, overnight = self.store.bars("XYZ")
        self.assertEqual(restored, stored)
        self.assertEqual(overnight["market_session"], "overnight")
        self.assertEqual(overnight["provider_session"], "overnight")
        self.assertEqual(overnight["trading_day"], "2026-11-30")
        self.assertEqual(self.store.coverage("legacy"), [{key: value for key, value in legacy.items() if key != "replayed"}])

    def test_nonregular_early_premarket_observation_is_distinct_from_provider_overnight(self):
        self.now = datetime.fromisoformat("2026-11-30T04:15:00-05:00")
        rows = [
            bar(start="2026-11-30T03:55:00-05:00", session="overnight"),
            bar(start="2026-11-30T04:00:00-05:00", session="pre", market_session="overnight"),
            bar("INVALID", start="2026-11-30T04:00:00-05:00", session="overnight"),
        ]
        receipt = self.store.record("early", rows, extended=True)
        self.assertEqual(receipt["inserted"], 2)
        self.assertEqual(receipt["rejections"], {"invalid_session_provenance": 1})
        self.assertEqual([(row["market_session"], row["provider_session"]) for row in self.store.bars("XYZ")],
                         [("overnight", "overnight"), ("overnight", "pre")])

    def test_coverage_between_counts_distinct_usable_receipts_inclusively(self):
        beginning = self.now
        self.assertEqual(self.store.coverage_between(beginning, beginning), 0)
        self.assertFalse(self.path.exists())
        self.store.record("one", [bar()], batch_id="first")
        self.store.record("one", [bar()], batch_id="second")
        self.store.record("invalid", [bar(volume=0)])
        self.assertEqual(self.store.coverage_between(beginning, beginning), 1)
        self.now += timedelta(seconds=30)
        self.store.record("two", [bar()])
        self.assertEqual(self.store.coverage_between(beginning, self.now), 2)
        self.assertEqual(self.store.coverage_between(self.now, self.now), 1)
        self.assertEqual(self.store.coverage_between(beginning, self.now - timedelta(microseconds=1)), 1)


if __name__ == "__main__":
    unittest.main()
