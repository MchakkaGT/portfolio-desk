import os
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from robinhood_review.history import compare_snapshots, list_snapshots, save_snapshot


def snapshot(balance="100", positions=None, account="1234", currency="USD"):
    return {
        "account_last4": account,
        "account_number": "FAKE-RAW-1234",
        "currency": currency,
        "account_value": balance,
        "cash": "20",
        "buying_power": "15",
        "equities": {
            "price_basis": "close",
            "close_date": "2026-11-12",
            "unrealized_pnl": None,
            "positions": positions or [],
        },
    }


def position(symbol, quantity, value, weight):
    return {
        "symbol": symbol, "type": "long", "quantity": quantity,
        "market_value": value, "estimated_account_weight_pct": weight,
        "raw_account_number": "FAKE-RAW-1234",
    }


class HistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private" / "history.sqlite3"

    def save(self, data, when):
        return save_snapshot(data, path=self.path, captured_at=datetime.fromisoformat(when))

    def test_saves_normalized_data_and_orders_capture_times(self):
        self.assertEqual(list_snapshots(path=self.path), [])
        self.assertFalse(self.path.exists())
        row = {
            **position("ABC", "0.5", "20", "20"),
            "last_price": "42", "last_price_at": "2026-11-12T22:00:00Z",
            "last_price_change_pct": "5.00", "day_pnl_estimate": "1.00", "unrealized_pnl_pct": "7.50",
        }
        newest = self.save(snapshot(positions=[row]), "2026-11-12T18:00:00-05:00")
        oldest = self.save(snapshot(), "2026-11-10T23:00:00+00:00")
        another_account = self.save(snapshot(account="5678"), "2026-11-11T23:00:00+00:00")
        self.assertEqual(list_snapshots(path=self.path), [newest, another_account, oldest])
        self.assertEqual(list_snapshots(path=self.path, account_last4="1234"), [newest, oldest])
        saved_position = list_snapshots(path=self.path)[0]["snapshot"]["equities"]["positions"][0]
        for key in ("last_price", "last_price_at", "last_price_change_pct", "day_pnl_estimate", "unrealized_pnl_pct"):
            self.assertEqual(saved_position[key], row[key])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertNotIn(b"FAKE-RAW-1234", self.path.read_bytes())

    def test_balance_and_position_changes_preserve_unknown_prices(self):
        first = self.save(snapshot(positions=[
            position("ABC", "0.125", "20", "20"),
            position("DEF", "1", None, None),
            position("OLD", "4", "40", "40"),
        ]), "2026-11-10T23:00:00+00:00")
        last = self.save(snapshot(balance="110", positions=[
            position("ABC", "0.5", "22", "20"),
            position("DEF", "1", "7", "6.36"),
            position("NEW", "1", "9", "8.18"),
        ]), "2026-11-12T23:00:00+00:00")
        result = compare_snapshots(first, last)
        positions = {row["symbol"]: row for row in result["positions"]}
        self.assertEqual(result["balances"]["account_value"]["change"], "10.00")
        self.assertEqual(positions["ABC"]["quantity"]["change"], "0.375")
        self.assertEqual(positions["ABC"]["weight_pct"]["change"], "0.00")
        self.assertIsNone(positions["DEF"]["market_value"]["change"])
        self.assertEqual(positions["NEW"]["status"], "added")
        self.assertEqual(positions["NEW"]["weight_pct"]["change"], "8.18")
        self.assertEqual(positions["OLD"]["status"], "removed")
        self.assertEqual(positions["OLD"]["market_value"]["change"], "-40.00")

    def test_comparison_rejects_other_accounts_and_reversed_captures(self):
        first = self.save(snapshot(), "2026-11-10T23:00:00+00:00")
        last = self.save(snapshot(), "2026-11-12T23:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "earlier snapshot"):
            compare_snapshots(last, first)
        with self.assertRaisesRegex(ValueError, "same account"):
            compare_snapshots(first, {**last, "account_last4": "5678"})
