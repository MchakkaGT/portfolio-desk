"""Unattended contract smoke test: real public quotes, labeled fixture forecasts.

No AI calls, orders, authoritative paper ledger access, or investment claims.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from time import sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from robinhood_review.codex_mcp import CodexMcp
from robinhood_review.job_workflows import FORECAST_CONTRACT, LimitedBroker
from robinhood_review.jobs import JobQueue
from robinhood_review.paper_decisions import DecisionJournal
from robinhood_review.paper_pipeline import RunJournal, _capture_forecast_inputs, _choose


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--codex", required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(mode=0o700, exist_ok=False)
    result = {"started_at": datetime.now(timezone.utc).isoformat(),
              "mode": "isolated_contract_fixture_with_real_public_quotes", "model_calls": 0,
              "investment_forecasts": False, "authoritative_ledger_access": False}
    queue = JobQueue(args.output_dir / "automation.sqlite3")
    queue.initialize()
    due = (datetime.now(timezone.utc) + timedelta(seconds=2)).replace(microsecond=0)
    queue.enqueue_check(due)
    sleep(2)
    job = queue.running(queue.claim({"paper_check"}))
    journal = DecisionJournal(args.output_dir / "paper-decisions.sqlite3", check=lambda: queue.check(job))
    try:
        rows = {ticker: {"ticker": ticker, "trade_kind": "market", "sources": ["market"],
                         "window": {"exit_after": (datetime.now(timezone.utc)+timedelta(days=3)).isoformat()},
                         "allowed_strategies": ["shares", "pass"]} for ticker in ("SPY", "MSFT")}
        with CodexMcp(args.codex, timeout=20, disabled_stdio_servers=("portfolio-desk-paper",)) as raw:
            benchmark = _capture_forecast_inputs(rows, LimitedBroker(raw, queue, job), extended=True)
        if any(not row.get("forecast_reference") for row in rows.values()):
            raise ValueError("Fresh public quote inputs were unavailable for scheduled contract verification.")
        fixture = {"ticker": "SPY", "strategy": "pass", "reason": "weak_signal",
                   "rationale": "Explicit contract-validation fixture, not an investment assessment.",
                   "thesis": "Fixture", "alternative": "Fixture", "invalidation": "Fixture",
                   "direction": "up", "expected_underlying_pct": 1, "confidence": .5, "probability_up": .5,
                   "expected_return_range_pct": {"low": -4, "high": 6, "coverage": .8},
                   "probability_basis": "Labeled deterministic schema test values, not researched probabilities.",
                   "uncertainty": "These values test persistence only and must not enter investment metrics.",
                   "evidence_basis": ["A real public quote supplies the anchor for an isolated fixture."],
                   "forecast_unavailable_reason": ""}
        invalid = {**fixture, "ticker": "MSFT", "probability_up": 1.5}
        entries = _choose(RunJournal(journal, job), rows, {"decisions": [fixture, invalid],
                          "forecast_contract": FORECAST_CONTRACT}, [], benchmark, set())
        receipts = DecisionJournal(journal.path).for_job(job["id"], stage="analyst")
        if (entries or len(receipts) != 2 or receipts[0]["disposition"] != "rejected"
                or receipts[0]["forecast"].get("probability_up") != "0.5"
                or receipts[1]["disposition"] != "unavailable" or receipts[1]["forecast"] is not None
                or not receipts[1]["evidence"].get("forecast_validation_error")):
            raise ValueError("Forecast persistence, pass isolation or invalid-output diagnostics failed.")
        result.update(status="passed", durable_receipts=2, measurable_fixture_passes=1,
                      correctly_rejected_invalid_contracts=1, virtual_entries=0, quotes=list(rows))
        queue.complete(job, result)
    except Exception as exc:
        result.update(status="failed", error_type=type(exc).__name__, error=str(exc))
        queue.fail(job, "Scheduled forecast-contract verification failed.", retry=False)
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    (args.output_dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
