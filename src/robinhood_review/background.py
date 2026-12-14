"""Run Portfolio Desk independently of the Codex desktop conversation."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep

from .codex_mcp import CodexMcpError
from .data_paths import DATA_DIR
from .intraday_store import IntradayStore
from .job_workflows import RESEARCH_USAGE_LIMIT, WorkflowError, run_workflow
from .jobs import JobQueue, LostLease, PAPER_LANE, TIMEOUT
from .paper_decisions import DecisionJournal
from .paper_mcp import require_plain_path
from .paper_policy import BROAD_POLICY, POLICY


def queue_at(directory):
    from .overnight import settings

    try:
        limits = settings(directory)["budget"]
    except (ValueError, OSError):
        limits = None
    return JobQueue(directory / "automation.sqlite3", research_limits=limits)


def work(queue, job, directory):
    try:
        job = queue.running(job)
        result = run_workflow(queue, job, directory)
        if result.get("persisted") is not True:
            raise WorkflowError("The workflow did not confirm a persisted result.")
        if job["workflow"] == "paper_compare" and result.get("comparison") == "incomplete":
            raise WorkflowError("Paired research did not complete; its partial results are retained in the experiment report.")
        queue.complete(job, result)
    except LostLease:
        return
    except (CodexMcpError, WorkflowError) as exc:
        if os.environ.get("PORTFOLIO_DESK_INTRADAY_MODE") in {"research", "trade"} and str(exc) == RESEARCH_USAGE_LIMIT:
            try:
                queue.defer_event_research(job)
            except LostLease:
                return
        queue.fail(job, str(exc), retry=exc.retryable)
    except subprocess.TimeoutExpired:
        queue.fail(job, "A research dependency exceeded its time limit.", retry=True)
    except sqlite3.OperationalError as exc:
        locked = "locked" in str(exc).lower()
        queue.fail(job, "The local database was busy." if locked else "A local database operation failed.", retry=locked)
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        location = f"{Path(frame.filename).name}:{frame.lineno}"
        queue.fail(job, f"The workflow stopped with {type(exc).__name__} in {location}.", retry=False)


def launch(queue, job, directory):
    # Deliver attempt credentials through the pipe, not the process command line.
    kwargs = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    # The protected launcher runs with -I, so use its explicit path in a cold worker too.
    launcher = Path(__file__).resolve().parents[2] / "scripts" / "serve_background.py"
    child = subprocess.Popen([sys.executable, "-I", str(launcher), "--data-dir", str(directory), "work"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", **kwargs)
    try:
        with child.stdin as pipe:
            json.dump({"id": job["id"], "lease": job["lease"]}, pipe)
    except OSError:
        stop(child)
        raise
    return child


def stop(child):
    if child.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                        "/PID", str(child.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if child.poll() is None:
        child.kill()
    child.wait(timeout=5)


def serve(queue, directory, *, recurring=True, duration=None, poll_seconds=3, intraday=None, extended=False):
    """Bound concurrency to one worker per lane, reserving a lane for Paper Lab."""
    workers = {}
    end = monotonic() + duration if duration is not None else float("inf")
    allowed = set(TIMEOUT) if recurring else {"paper_check", "paper_entry_check"}
    if not recurring or intraday not in {"research", "trade"}:
        allowed -= {"paper_event", "paper_compare"}
    if not recurring or not intraday:
        allowed -= {"paper_probe"}
    if not recurring or not extended:
        allowed -= {"overnight_checkpoint"}
    try:
        while monotonic() < end or workers:
            for key, (child, job, deadline) in list(workers.items()):
                status = child.poll()
                if status is not None:
                    queue.fail(job, f"Worker exited before reporting completion (exit {status}).", retry=True)
                elif monotonic() >= deadline:
                    stop(child)
                    queue.fail(job, "Worker exceeded its execution time limit.", retry=True)
                else:
                    continue
                del workers[key]
            queue.tick(recurring=recurring, intraday=bool(intraday), extended=extended)
            while monotonic() < end and len(workers) < (5 if intraday else 4):
                blocked = set(workers)
                if blocked & PAPER_LANE:
                    blocked.update(PAPER_LANE)
                job = queue.claim(allowed - blocked)
                if job is None:
                    break
                key = job["workflow"]
                try:
                    child = launch(queue, job, directory)
                except OSError:
                    queue.fail(job, "Windows could not launch the workflow worker.", retry=True)
                    continue
                remaining = (datetime.fromisoformat(job["lease_until"]) - datetime.now(timezone.utc)).total_seconds()
                workers[key] = (child, job, monotonic() + min(TIMEOUT[key], max(0, remaining - 2)))
            sleep(poll_seconds)
    finally:
        for child, job, _ in workers.values():
            stop(child)
            queue.fail(job, "The background scheduler stopped during execution.", retry=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--codex", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve")
    run.add_argument("--diagnostics-only", action="store_true")
    run.add_argument("--duration", type=int)
    run.add_argument("--entry-policy", choices=(POLICY, BROAD_POLICY))
    run.add_argument("--intraday", choices=("monitor", "research", "trade"))
    run.add_argument("--extended", action="store_true")
    diagnostic = commands.add_parser("enqueue-check")
    diagnostic.add_argument("at", type=datetime.fromisoformat)
    diagnostic.add_argument("--overlap", action="store_true", help="Also schedule the three normal research workflows for this instant.")
    diagnostic.add_argument("--live-entry", action="store_true", help="Use observed regular-session prices in a separate test ledger.")
    commands.add_parser("status")
    commands.add_parser("intraday-status", help="Read recent completed-bar coverage and local storage size.")
    retry = commands.add_parser("retry")
    retry.add_argument("execution_id")
    logs = commands.add_parser("log")
    logs.add_argument("execution_id")
    receipts = commands.add_parser("decisions", help="Read the decision records from one scheduled execution.")
    receipts.add_argument("execution_id")
    receipts.add_argument("--stage")
    evidence = commands.add_parser("decision-evidence", help="Export scored forecasts for chronological evaluation.")
    evidence.add_argument("--signals", action="store_true",
                          help="Export every shadow decision with observed or unknown fixed-horizon market outcomes.")
    comparison = commands.add_parser("forward-experiments", help="Report matched prospective model comparisons.")
    comparison.add_argument("--bull-bear", action="store_true", help="Report the structured bull/bear prompt experiment.")
    comparison.add_argument("--as-of", help="Report using only records available by this zoned timestamp.")
    commands.add_parser("work")
    args = parser.parse_args(argv)
    if args.codex is not None:
        os.environ["PORTFOLIO_DESK_CODEX"] = str(args.codex)
    directory = args.data_dir.absolute()
    queue = queue_at(directory)
    try:
        for suffix in ("", "-wal", "-shm", "-journal"):
            require_plain_path(queue.path.with_name(queue.path.name + suffix))
        if args.command == "status":
            print(json.dumps(queue.diagnostics(), indent=2))
            return
        if args.command == "intraday-status":
            print(json.dumps(IntradayStore(directory / "intraday.sqlite3").status(limit=3), indent=2))
            return
        if args.command == "forward-experiments":
            from .bull_bear import VERSION as BULL_BEAR_VERSION
            from .forward_experiments import ExperimentStore, VERSION as CONTEXT_VERSION

            protocol = BULL_BEAR_VERSION if args.bull_bear else CONTEXT_VERSION
            print(json.dumps(ExperimentStore(directory).report(protocol=protocol, as_of=args.as_of), indent=2))
            return
        if args.command in {"decisions", "decision-evidence"}:
            journal = DecisionJournal(directory / "paper-decisions.sqlite3")
            for suffix in ("", "-wal", "-shm", "-journal"):
                require_plain_path(journal.path.with_name(journal.path.name + suffix))
            records = (journal.for_job(args.execution_id, stage=args.stage) if args.command == "decisions"
                       else journal.signal_evaluation_records() if args.signals else journal.evaluation_records())
            print(json.dumps(records, indent=2))
            return
        if args.command == "log":
            from contextlib import closing

            with closing(sqlite3.connect(f"{queue.path.as_uri()}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                records = [dict(row) for row in db.execute("SELECT at,attempt,state,detail FROM job_log "
                                                           "WHERE id=? ORDER BY seq", (args.execution_id,))]
            print(json.dumps(records, indent=2))
            return
        if args.command == "work":
            work(queue, json.load(sys.stdin), directory)
            return
        if not directory.is_dir():
            raise ValueError("The existing Portfolio Desk data directory is missing.")
        queue.initialize()
        if args.command == "enqueue-check":
            if args.at.utcoffset() is None:
                raise ValueError("Include a timezone offset for the scheduled check.")
            print(json.dumps({"execution_id": queue.enqueue_check(args.at, overlap=args.overlap, live_entry=args.live_entry)}))
        elif args.command == "retry":
            queue.retry_failed(args.execution_id)
            print(json.dumps({"execution_id": args.execution_id, "state": "retry_pending"}))
        else:
            if args.diagnostics_only and (args.entry_policy or args.intraday or args.extended):
                raise ValueError("A diagnostics-only worker cannot enable regular trading or monitoring.")
            if args.extended and not args.intraday:
                raise ValueError("Extended monitoring requires an intraday mode.")
            if args.intraday == "trade" and args.entry_policy != BROAD_POLICY:
                raise ValueError("Intraday virtual entries require the reviewed broad entry policy.")
            os.environ.pop("PORTFOLIO_DESK_REVIEWED_ENTRY_POLICY", None)
            os.environ.pop("PORTFOLIO_DESK_INTRADAY_MODE", None)
            os.environ.pop("PORTFOLIO_DESK_EXTENDED", None)
            if args.entry_policy:
                os.environ["PORTFOLIO_DESK_REVIEWED_ENTRY_POLICY"] = args.entry_policy
            if args.intraday:
                os.environ["PORTFOLIO_DESK_INTRADAY_MODE"] = args.intraday
            if args.extended:
                os.environ["PORTFOLIO_DESK_EXTENDED"] = "1"
            serve(queue, directory, recurring=not args.diagnostics_only, duration=args.duration, intraday=args.intraday,
                  extended=args.extended)
    except (OSError, ValueError, sqlite3.Error) as exc:
        # Avoid echoing broker responses or credential data into Windows task logs.
        parser.exit(1, f"Portfolio Desk background: {exc}\n")


if __name__ == "__main__":
    main()
