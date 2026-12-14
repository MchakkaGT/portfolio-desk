"""Run isolated lifecycle tests and optional official read-only feed checks unattended."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from robinhood_review.codex_mcp import CodexMcp
from robinhood_review.market_sessions import market_window
from robinhood_review.market import ExtendedQuoteError
from robinhood_review.paper_mcp import require_plain_path
from robinhood_review.practice import fresh_quote


def fingerprint(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        require_plain_path(path.with_name(path.name + suffix))
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        snapshot = sha256()
        for line in db.iterdump():
            snapshot.update(line.encode("utf-8"))
        return snapshot.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--production-ledger", type=Path, required=True)
    parser.add_argument("--codex", type=Path)
    args = parser.parse_args()
    require_plain_path(args.output_dir.absolute())
    args.output_dir.mkdir(parents=True, exist_ok=False)
    before = fingerprint(args.production_ledger)
    result = {"started_at": datetime.now(timezone.utc).isoformat(),
              "decision_inputs": "Declared synthetic provider and AI fixtures in temporary isolated ledgers",
              "production_ledger_written": False, "model_calls": 0}
    suite = unittest.defaultTestLoader.loadTestsFromNames(
        ["tests.test_paper_end_to_end", "tests.test_decision_policy", "tests.test_extended_execution",
         "tests.test_option_research", "tests.test_pipeline_verifier"])
    stream = io.StringIO()
    tests = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)
    result["tests"] = {"run": tests.testsRun, "failures": len(tests.failures),
                       "errors": len(tests.errors), "skipped": len(tests.skipped)}
    # Fixture tracebacks contain no brokerage data and support unattended failure diagnosis.
    if not tests.wasSuccessful():
        result["test_failure_details"] = stream.getvalue()[-12000:]
    result["feed_observations"] = []
    if args.codex:
        try:
            with CodexMcp(str(args.codex), timeout=15, disabled_stdio_servers=("portfolio-desk-paper",)) as client:
                for symbol in ("SPY", "MRVL", "NTAP"):
                    try:
                        quote = fresh_quote(client, {"kind": "stock", "symbol": symbol}, allow_extended=True)
                        result["feed_observations"].append({
                            "ticker": symbol, "status": "fresh_read_only_quote",
                            **{key: quote[key] for key in ("as_of", "bid", "ask", "source")}})
                    except ExtendedQuoteError as exc:
                        result["feed_observations"].append({"ticker": symbol, "status": "unavailable",
                                                            "reason_details": exc.detail})
                    except (ValueError, OSError) as exc:
                        result["feed_observations"].append({"ticker": symbol, "status": "unavailable",
                                                            "error_type": type(exc).__name__})
        except Exception as exc:
            result["feed_connection"] = {"status": "failed", "error_type": type(exc).__name__}
    unchanged = fingerprint(args.production_ledger) == before
    result["production_ledger_unchanged"] = unchanged
    window = market_window(datetime.now(timezone.utc))
    result["observed_market_session"] = window.name if window else "closed"
    feed_ok = not args.codex or any(item["status"] == "fresh_read_only_quote"
                                   for item in result["feed_observations"])
    result["status"] = "passed" if tests.wasSuccessful() and unchanged and feed_ok else "failed"
    result["limitations"] = [
        "Provider responses and AI decisions inside lifecycle tests are synthetic, with no investment-performance claim.",
        "Live feed observations are read-only. This diagnostic does not enter or close live-price paper positions.",
        "A naturally selected AI proposal and its production execution remain a separate forward observation."]
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    staging = args.output_dir / "result.tmp"
    staging.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    staging.replace(args.output_dir / "result.json")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
