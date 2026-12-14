"""Verify deployed quantitative evidence with public broker reads and an isolated journal.

Run once via Windows Task Scheduler. No model turn, order tools or authoritative
paper ledger is used. The result file is written only after durable records reload.
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from robinhood_review.codex_mcp import CodexMcp
from robinhood_review.investment_evidence import enrich
from robinhood_review.job_workflows import LimitedBroker
from robinhood_review.jobs import JobQueue
from robinhood_review.market import EASTERN, daily_bars
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_discovery import _fundamentals
from robinhood_review.paper_pipeline import RunJournal
from robinhood_review.paper_policy import ANALYSIS_VERSION, swing_scenarios


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--codex", required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(mode=0o700, exist_ok=False)
    result = {"started_at": datetime.now(timezone.utc).isoformat(), "analysis_version": ANALYSIS_VERSION,
              "mode": "isolated_public_market_evidence", "model_calls": 0, "authoritative_ledger_access": False}
    queue = JobQueue(args.output_dir / "automation.sqlite3")
    queue.initialize()
    due = (datetime.now(timezone.utc) + timedelta(seconds=2)).replace(microsecond=0)
    queue.enqueue_check(due)
    sleep(2)
    job = queue.running(queue.claim({"paper_check"}))
    check = lambda: queue.check(job)
    journal = DecisionJournal(args.output_dir / "paper-decisions.sqlite3", check=check)
    try:
        now = datetime.now(EASTERN)
        with CodexMcp(args.codex, timeout=20, disabled_stdio_servers=("portfolio-desk-paper",)) as raw:
            client = LimitedBroker(raw, queue, job)
            symbols = ["MSFT", "XOM"]  # Test inputs, not ongoing watch requests.
            history = daily_bars(client, [*symbols, "SPY"], now.date() - timedelta(days=550))
            history = {symbol: [row for row in bars if datetime.fromisoformat(row["timestamp"]) <= now]
                       for symbol, bars in history.items()}
            spy = {row["date"]: row["close"] for row in history["SPY"]}
            response = client.call("get_equity_fundamentals", {"symbols": symbols})
            fundamentals = {row["symbol"]: _fundamentals(row, now.date())
                            for row in response.get("results") or [] if row}
            rows = {}
            for symbol in symbols:
                if not fundamentals.get(symbol):
                    raise ValueError("Current official fundamentals are unavailable for a verification symbol.")
                aligned = [{**bar, "benchmark_close": spy[bar["date"]]} for bar in history[symbol]
                           if bar["date"] in spy][-80:]
                scenarios, count = swing_scenarios(aligned)
                rows[symbol] = {"history": aligned, "fundamentals": fundamentals[symbol],
                                "trade_kind": "market", "scenarios": scenarios, "scenario_count": count}
            frozen = json.dumps(rows, sort_keys=True)
            book = SimpleNamespace(summary=lambda: {"open_positions": [], "equity": "30000"})
            result["analysis"] = enrich(queue, job, args.output_dir, client, rows, book, RunJournal(journal, job),
                                         now=now, deadline=monotonic() + 100, briefs=[])
            if (result["analysis"]["financials_available"] != len(symbols) or
                    result["analysis"]["analyst_context_available"] != len(symbols)):
                raise ValueError("Scheduled verification requires real quarterly financials and dated analyst context for both symbols.")
            for row in rows.values():
                evidence = row.pop("investment_evidence")
                if evidence["signal"]["history_sessions"] < 200:
                    raise ValueError("The official completed history did not provide 200 sessions.")
            if json.dumps(rows, sort_keys=True) != frozen:
                raise ValueError("Enrichment changed the baseline execution scenarios.")
        reloaded = DecisionJournal(journal.path)
        receipts = reloaded.for_job(job["id"])
        signals = reloaded.signal_evaluation_records()
        if (len(receipts) != 4 or len(signals) != 4 or
                any(row["quantitative_version"] != ANALYSIS_VERSION for row in signals) or
                any(row["outcome_at"] is not None for row in signals)):
            raise ValueError("Durable evidence, signal linkage or unknown outcome checks failed.")
        result.update(status="passed", job_id=job["id"], durable_receipts=len(receipts),
                      linked_signal_horizons=len(signals), baseline_scenarios_unchanged=True)
        queue.complete(job, result)
    except Exception as exc:
        result.update(status="failed", error_type=type(exc).__name__, error=str(exc))
        queue.fail(job, "Scheduled quantitative verification failed.", retry=False)
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    temporary = args.output_dir / "result.tmp"
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    temporary.replace(args.output_dir / "result.json")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
