import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from robinhood_review.codex_mcp import CodexMcpError
from robinhood_review.paper_discovery import REVISION_URL, SEED_REVISION, Roster, discover, load_roster


NOW = datetime(2026, 11, 17, 16, tzinfo=timezone.utc)


def weekdays_before(end, count):
    days = []
    for offset in range(1, count * 2):
        day = end - timedelta(days=offset)
        if day.weekday() < 5:
            days.append(day)
        if len(days) == count:
            return sorted(days)
    raise AssertionError("Insufficient weekdays.")


class Feed:
    timeout = 1

    def __init__(self):
        self.calls = []
        self.days = weekdays_before(NOW.date(), 75)

    def call(self, tool, args):
        self.calls.append((tool, args["symbols"]))
        symbols = args["symbols"]
        if tool == "get_equity_historicals":
            rows = []
            for symbol in symbols:
                if symbol == "MISS":
                    continue
                bars = []
                for index, day in enumerate(self.days):
                    price = 100 + index * (0.2 if symbol == "SPY" else 0.8) + index % 3
                    volume = 100 if symbol == "THIN" else 200_000
                    if index == len(self.days) - 1 and symbol in {"SURGE", "SOFT", "QUIET"}:
                        price *= {"SURGE": 1.08, "SOFT": 1.05, "QUIET": 1.10}[symbol]
                        if symbol != "QUIET":
                            volume *= 2
                    bars.append({"begins_at": f"{day.isoformat()}T00:00:00Z", "session": "reg",
                                 "open_price": price, "high_price": price + 1, "low_price": price - 1,
                                 "close_price": price, "volume": volume})
                rows.append({"symbol": symbol, "bars": bars})
            return {"results": rows}
        if tool == "get_equity_quotes":
            return {"results": [{"close": {"symbol": symbol, "date": (self.days[-1] + timedelta(days=symbol == "NEWS")).isoformat(), "price": "161.00",
                                          "interpolated": symbol == "FAKE", "source": "sip-close"}} for symbol in symbols]}
        if tool == "get_equity_fundamentals":
            return {"results": [{"symbol": symbol, "market_date": NOW.date().isoformat(), "pe_ratio": "24.1",
                                 "pb_ratio": None, "market_cap": "50000000000"} for symbol in symbols]}
        raise AssertionError(f"Unexpected call {tool}")


class RosterTests(unittest.TestCase):
    def test_license_seed_and_expired_offline_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            seed = load_roster(path, now=NOW, refresh=False)
            self.assertEqual((len(seed.symbols), seed.source["revision"]), (503, SEED_REVISION))
            self.assertIn("BRK.B", seed.symbols)
            self.assertTrue(seed.stale)
            self.assertFalse(seed.expired)
            self.assertTrue(load_roster(path, now=NOW + timedelta(days=36), refresh=False).expired)
            self.assertFalse(path.exists())

    def test_fixed_refresh_and_guarded_atomic_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            seed = load_roster(path, now=NOW, refresh=False)
            checked = []
            calls = []

            def fetch(url):
                calls.append(url)
                if url == REVISION_URL:
                    return json.dumps([{"sha": SEED_REVISION, "commit": {"committer": {"date": "2026-11-05T03:55:16Z"}}}])
                return "Symbol\n" + "\n".join(seed.symbols)

            fresh = load_roster(path, now=NOW, fetch=fetch, check=lambda: checked.append(path.exists()))
            self.assertEqual(fresh.symbols, seed.symbols)
            self.assertEqual(fresh.source["origin"], "refreshed")
            self.assertEqual(checked, [False, False])
            self.assertEqual(len(calls), 2)
            self.assertIn(SEED_REVISION, calls[1])
            cached = load_roster(path, now=NOW + timedelta(days=1), fetch=fetch)
            self.assertEqual(cached.source["origin"], "cache")
            self.assertEqual(len(calls), 2)

            def invalid(_url):
                return '{"bad": true}'

            fallback = load_roster(path, now=NOW + timedelta(days=8), fetch=invalid)
            self.assertTrue(fallback.stale)
            self.assertIn("failed", fallback.source["warning"])
            self.assertEqual(fallback.symbols, seed.symbols)

    def test_stopped_lease_leaves_existing_cache_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            seed = load_roster(path, now=NOW, refresh=False)
            responses = iter([
                json.dumps([{"sha": SEED_REVISION, "commit": {"committer": {"date": "2026-11-05T03:55:16Z"}}}]),
                "Symbol\n" + "\n".join(seed.symbols),
            ])
            checks = iter([None, RuntimeError("stopped")])

            def check():
                if exception := next(checks):
                    raise exception

            with self.assertRaisesRegex(RuntimeError, "stopped"):
                load_roster(path, now=NOW, fetch=lambda _: next(responses), check=check)
            self.assertEqual(list(path.parent.iterdir()), [])


class DiscoveryTests(unittest.TestCase):
    def test_finalist_gets_original_deferred_move_without_reprioritizing_older_tickets(self):
        tickets = [{"ticker": symbol, "reason": "unusual_tape", "observed_at": NOW.isoformat(),
                    "evidence": {"direction": "up", "metrics": {"move_pct": 2, "relative_volume": 3,
                                                               "private_field": 999}}}
                   for symbol in ("SOFT", "QUIET", "SURGE")]
        result = discover(Feed(), Roster(("SURGE",), {}), now=NOW, candidate_limit=1, deferred=tickets)
        row, = result["shortlist"]
        self.assertEqual(row["symbol"], "SURGE")
        event, = [event for event in row["events"] if event["source"] == "deferred_signal"]
        self.assertEqual(event["observed_at"], NOW.isoformat())
        self.assertEqual(event["original_signal"], {"direction": "up", "move_pct": 2, "relative_volume": 3})

    def test_unusual_completed_move_reserves_one_shortlist_slot(self):
        roster = Roster(("QUIET", "SOFT", "SURGE"), {})
        result = discover(Feed(), roster, now=NOW, candidate_limit=1)
        rows = {row["symbol"]: row for row in result["records"]}
        self.assertEqual(result["coverage"]["unusual_market_moves"], 2)
        self.assertEqual(result["shortlist"][0]["symbol"], "SURGE")
        self.assertNotIn("market_move", rows["QUIET"]["sources"])
        event = rows["SURGE"]["events"][0]
        self.assertEqual(event["source"], "market_move")
        self.assertEqual(event["date"], "2026-11-16")
        self.assertEqual(event["relative_volume_20"], 2)
        self.assertGreater(event["relative_move_to_spy_pp"], 2)

    def test_valuation_uses_only_comparable_positive_ratios(self):
        from robinhood_review.paper_discovery import _apply_fundamental_scores

        data = [(10, "One", "up"), (15, "One", "up"), (25, "One", "down"),
                (-5, "One", "up"), (3, "Two", "up"), (None, None, "up")]
        rows = [{"score": 1.0, "direction": direction, "metrics": {},
                 "fundamentals": {"pe_ttm": pe, "sector": sector}} for pe, sector, direction in data]
        _apply_fundamental_scores(rows)
        self.assertGreater(rows[0]["score"], 1)
        self.assertEqual(rows[1]["score"], 1)
        self.assertGreater(rows[2]["score"], 1)
        self.assertTrue(all(row["score"] == 1 for row in rows[3:]))

    def test_settled_close_can_be_newer_than_the_last_observed_history_bar(self):
        from robinhood_review.paper_discovery import _reference

        row = {"close": {"date": "2026-11-16", "interpolated": False, "price": "100", "source": "sip-close"}}
        reference = _reference(row, NOW, "2026-11-13")
        self.assertEqual(reference["price"], 100.0)
        self.assertFalse(reference["matches_latest_history_bar"])
        self.assertIsNone(_reference(row, NOW, "2026-11-17"))

    def test_technical_ranking_event_coverage_and_official_references(self):
        roster = Roster(tuple(f"Z{i:02}" for i in range(36)), {"source_url": "fixture"})
        feed = Feed()
        candidates = discover(feed, roster, now=NOW, scan_limit=24, candidate_limit=5,
                              holdings=["HOLD", "THIN", "MISS"], watchlist=["FAKE"],
                              news=[{"ticker": "NEWS", "key": "news:fixture"}],
                              earnings=[{"symbol": "EARN", "report": {"date": "2026-11-20", "verified": True, "timing": "pm"}},
                                        {"symbol": "NOPE", "report": {"date": "2026-11-20", "verified": False}}])
        records = {row["symbol"]: row for row in candidates["records"]}
        self.assertEqual(records["THIN"]["reason"], "below_price_or_liquidity_floor")
        self.assertEqual(records["MISS"]["status"], "unavailable")
        self.assertNotIn("NOPE", records)
        shortlist = {row["symbol"]: row for row in candidates["shortlist"]}
        self.assertTrue({"EARN", "NEWS", "HOLD", "FAKE"} <= shortlist.keys())
        self.assertEqual(shortlist["EARN"]["events"][0]["timing"], "pm")
        self.assertGreater(shortlist["NEWS"]["metrics"]["relative_strength_to_spy_20_pp"], 0)
        self.assertEqual(shortlist["NEWS"]["fundamentals"]["pe_ttm"], 24.1)
        self.assertIsNone(shortlist["NEWS"]["fundamentals"]["price_to_book"])
        self.assertEqual(shortlist["HOLD"]["reference"]["price"], 161.0)
        self.assertIsNone(shortlist["NEWS"]["reference"])
        self.assertIsNone(shortlist["FAKE"]["reference"])
        self.assertEqual(len(shortlist["NEWS"]["history"]), 75)
        self.assertTrue(all(len(batch) <= (10 if tool == "get_equity_historicals" else 20) for tool, batch in feed.calls))

    def test_rotation_covers_roster_without_repeating_weekend(self):
        from robinhood_review.paper_discovery import _rotation

        roster = tuple(f"Z{i:03}" for i in range(503))
        weekdays = [date(2026, 11, day) for day in (12, 13, 16)]
        slots = [datetime(day.year, day.month, day.day, hour, 30, tzinfo=timezone.utc)
                 for day in weekdays for hour in (15, 18, 20)]
        chunks = [_rotation(roster, slot, 60) for slot in slots]
        self.assertEqual(len(set(chunk[1] for chunk in chunks)), 9)
        self.assertEqual(set().union(*(set(chunk[0]) for chunk in chunks)), set(roster))

    def test_backpressure_and_deadline_preserve_all_requested_records(self):
        roster = Roster(tuple(f"Z{i:02}" for i in range(28)), {})
        feed = Feed()
        with patch("robinhood_review.paper_discovery.monotonic", return_value=20):
            unavailable = discover(feed, roster, now=NOW, deadline=20, scan_limit=28)
        self.assertEqual(unavailable["coverage"]["not_attempted"], 28)
        self.assertFalse(feed.calls)
        self.assertTrue(all(row["reason"] == "discovery_deadline" for row in unavailable["records"]))

        def unreliable(tool, args):
            if args["symbols"] != ["SPY"]:
                raise CodexMcpError("temporary failure")
            return Feed.call(feed, tool, args)

        with patch.object(feed, "call", side_effect=unreliable):
            interrupted = discover(feed, roster, now=NOW, scan_limit=28)
        self.assertEqual(interrupted["coverage"]["unavailable"], 20)
        self.assertEqual(interrupted["coverage"]["not_attempted"], 8)
        self.assertEqual(interrupted["records"][-1]["reason"], "official_broker_backpressure")
