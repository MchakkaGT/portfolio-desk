"""Run a lightweight market and position probe without calling the research model."""

from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import os
from time import monotonic

from .__main__ import account_for, pages
from .codex_mcp import CodexMcpError
from .intraday_data import collect, rotation_symbols
from .intraday_store import IntradayStore
from .job_workflows import _watchlist, WorkflowError
from .jobs import TIMEOUT
from .market import EASTERN, earnings_calendar
from .market_sessions import in_regular_session, market_window
from .overnight import DEFAULT_THRESHOLDS, settings
from .paper_decisions import DecisionJournal, assess_due
from .paper_discovery import load_roster
from .paper_mcp import GuardedBook, require_plain_path
from .paper_policy import INTRADAY_POLICY, event_window
from .paper_reviews import review_closed_trades
from .practice import monitor
from .research import dashboard_ready, list_research


def _reported_earnings(row, window, now):
    """Recognize a material confirmed EPS surprise observed in the current coverage window."""
    report, eps = row.get("report") or {}, row.get("eps") or {}
    release_date, timing = report.get("date"), report.get("timing")
    if not report.get("verified") or not row.get("symbol"):
        return None
    expected_report = (window.start.date().isoformat(), "pm") if window.name in {"overnight", "after_hours"} else (
        now.date().isoformat(), "am")
    if (release_date, timing) != expected_report:
        return None
    try:
        actual, estimate = (Decimal(str(eps[key])) for key in ("actual", "estimate"))
        if not actual.is_finite() or not estimate.is_finite():
            return None
        surprise = (actual - estimate) / max(abs(estimate), Decimal(".10")) * 100
    except (InvalidOperation, KeyError):
        return None
    if abs(surprise) < 20:
        return None
    return {"reason": "earnings_surprise", "event_date": release_date,
            "evidence": {"actual_eps": str(actual), "estimated_eps": str(estimate),
                         "surprise_pct": str(round(surprise, 4)), "source": "Robinhood verified earnings calendar"}}


def _focus(client, directory, now, *, deadline, include_results=False):
    unavailable = []
    request_budget = getattr(client, "timeout", 15)
    holdings, calendar, releases = [], [], {}
    if monotonic() + 2 * request_budget + 20 < deadline:
        try:
            account = account_for(client, None)
            positions = pages(client, "get_equity_positions", {"account_number": account["account_number"]}, "positions", "next")
            holdings = [row["symbol"] for row in positions if row.get("symbol") and row.get("type") != "empty"][:12]
        except (CodexMcpError, WorkflowError):
            unavailable.append("holdings")
    else:
        unavailable.append("holdings")
    if monotonic() + request_budget + 20 < deadline:
        try:
            window = market_window(now)
            rows = (client.call("get_earnings_calendar", {"start_date": window.start.date().isoformat(), "days": 4,
                                                         "filter": "high_market_cap"}).get("results") or []
                    if include_results else earnings_calendar(client, 3))
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if include_results and (release := _reported_earnings(row, window, now)):
                    releases[row["symbol"]] = release
                if (row.get("eps") or {}).get("actual") is not None:
                    continue
                try:
                    event_window(row["report"], now)
                except (ValueError, TypeError, KeyError):
                    continue
                calendar.append(row["symbol"])
        except (CodexMcpError, WorkflowError):
            unavailable.append("earnings")
    else:
        unavailable.append("earnings")
    news = {}
    active = market_window(now)
    first_date = active.start.date() if active and active.name == "overnight" else now.date()
    for brief in list_research(path=directory / "research.sqlite3", kind="news"):
        if (first_date.isoformat() <= (brief.get("event_date") or "") <= now.date().isoformat()
                and brief.get("ticker")
                and dashboard_ready(brief)):
            news.setdefault(brief["ticker"], {"reason": "material_news", "event_date": brief["event_date"],
                                              "evidence": {"research_key": brief.get("key"), "brief_id": brief["id"],
                                                           "title": brief["title"]}})
    news = {**news, **releases}
    return holdings, calendar[:8], news, unavailable


def _triggers(data, news):
    triggers = []
    for event in data["events"]:
        triggers.append({"ticker": event["ticker"], "reason": "unusual_tape",
                         "observed_at": event["window_end"], "evidence": {
                             "direction": event["direction"], "score": event["score"], "tags": event["tags"],
                             "window_start": event["window_start"], "window_end": event["window_end"],
                             "metrics": event["evidence"], "criteria": data["criteria"]}})
    tape = {item["symbol"]: item.get("metrics") for item in data["records"]
            if item["status"] in {"clear", "qualified"}}
    movers = {topic["ticker"] for topic in triggers}
    for ticker, brief in news.items():
        if ticker in movers or not tape.get(ticker):
            continue
        metrics = tape[ticker]
        triggers.append({"ticker": ticker, "reason": brief["reason"],
                         "observed_at": metrics["window_end"], "evidence": {
                             **brief["evidence"], "event_date": brief["event_date"],
                             "metrics": metrics, "criteria": {"event_date": brief["event_date"], "requires_completed_tape": True}}})
    return triggers


def _record_trigger(journal, job, trigger, receipt):
    status = "queued" if receipt.get("same_probe") else receipt["status"]
    ticker, reason = trigger["ticker"], trigger["reason"]
    # One durable evaluation per trigger source in one sampling slot. On retry,
    # keep the first decision even if the queue already contains the event.
    journal.record(job["id"], f"intraday:{ticker}:{reason}", ticker=ticker, source="intraday_trigger",
                   stage="intraday_detection", policy=INTRADAY_POLICY,
                   disposition="accepted" if status == "queued" else "skipped",
                   reasons=[{"code": status, "category": "missing_data" if status in
                             {"canonical_bar_conflict", "bar_archive_incomplete"} else "schedule",
                             "message": status.replace("_", " ")}],
                   evidence={"trigger": trigger, "queued_execution": receipt.get("job_id")})


def run_probe(queue, job, directory, client):
    check = lambda: queue.check(job)
    now = datetime.now(EASTERN)
    slot = datetime.fromisoformat(job["scheduled"])
    extended = os.environ.get("PORTFOLIO_DESK_EXTENDED") == "1"
    window = market_window(now)
    if (window is None or (not extended and not in_regular_session(now))
            or market_window(slot) != window or not timedelta(0) <= now - slot <= timedelta(minutes=2)):
        return {"persisted": True, "status": "stale_slot", "bars_saved": 0}
    mode = os.environ.get("PORTFOLIO_DESK_INTRADAY_MODE")
    config_ok = True
    config = {"thresholds": DEFAULT_THRESHOLDS, "cooldown_minutes": 30, "budget": None}
    if extended:
        try:
            config = settings(directory)
        except (ValueError, OSError):
            config_ok = False
    lease_end = datetime.fromisoformat(job["lease_until"])
    worker_end = datetime.fromisoformat(job["started"]) + timedelta(seconds=TIMEOUT["paper_probe"])
    seconds_remaining = (min(lease_end, worker_end) - now).total_seconds()
    deadline = monotonic() + max(0, seconds_remaining - 10)
    path = directory / "paper.sqlite3"
    book = GuardedBook(path, check) if path.is_file() else None
    opened = book.summary()["open_positions"] if book else []
    if book:
        marks = monitor(book, mcp_factory=lambda: nullcontext(client), positions_only=True,
                        allow_extended=extended, execute_extended=mode == "trade")
        if marks["closed"]:
            review_closed_trades(book)
    else:
        marks = {"marked": [], "closed": [], "unavailable": [{"reason": "Paper ledger unavailable."}]}
    journal = DecisionJournal(directory / "paper-decisions.sqlite3", check=check)
    outcome_budget = max(0, min(22, deadline - monotonic() - 35))
    outcomes = assess_due(journal, client, budget_seconds=outcome_budget, forecast_only=True)
    holdings, upcoming, news, unavailable = _focus(client, directory, now, deadline=deadline,
                                                    include_results=extended and window.name != "regular")
    roster_path = directory / "sp500-roster.json"
    require_plain_path(roster_path)
    roster = load_roster(roster_path, now=now, refresh=False)
    priority = [row["instrument"]["symbol"] for row in opened]
    priority.extend(_watchlist(directory))
    priority.extend(holdings)
    priority.extend(upcoming)
    priority.extend(list(news)[:7])
    selection = rotation_symbols(() if roster.expired else roster.symbols, slot, priority=priority, extended=extended)
    data = collect(client, selection["symbols"], now=now, deadline=deadline, extended=extended,
                   thresholds=config["thresholds"] if extended and window.name != "regular" else None)
    store = IntradayStore(directory / "intraday.sqlite3", check=check)
    saved = store.record(job["id"], data["bars"], batch_id=f"attempt-{job['attempt']}",
                         requested_symbols=[*dict.fromkeys([*selection["symbols"], "SPY"])],
                         window_start=data.get("window_start"), window_end=data["window_end"], extended=extended)
    if not saved["valid"]:
        raise WorkflowError("The intraday monitor received no completed regular-session bars.", retryable=True)
    as_of = datetime.fromisoformat(data["window_end"])
    current_symbols = {ticker for ticker, coverage in saved["by_symbol"].items()
                       if datetime.fromisoformat(coverage["last_completed_at"]) == as_of}
    missing_latest = "SPY" not in current_symbols or (selection["symbols"] and len(current_symbols - {"SPY"}) == 0)
    if missing_latest and job["attempt"] == 1:
        raise WorkflowError("The latest completed intraday bar was not yet available.", retryable=True)
    conflicts = {ticker for ticker, coverage in saved["by_symbol"].items() if coverage["conflict"]}
    input_counts = Counter(bar["ticker"] for bar in data["bars"])
    incomplete = {ticker for ticker, count in input_counts.items()
                  if sum(saved["by_symbol"].get(ticker, {}).get(key, 0) for key in ("inserted", "duplicate", "conflict")) != count}
    triggers = _triggers(data, news)
    eligible = config_ok and mode in {"research", "trade"}
    statuses = {}
    # The deterministic collector ranks tape triggers before this point. Queue
    # the first eligible event while remembering every other meaningful alert.
    admitted = None
    for trigger in triggers:
        if "SPY" in conflicts or trigger["ticker"] in conflicts:
            receipt = {"status": "canonical_bar_conflict", "job_id": None}
        elif {"SPY", trigger["ticker"]} & incomplete or not {"SPY", trigger["ticker"]} <= current_symbols:
            receipt = {"status": "bar_archive_incomplete", "job_id": None}
        elif not eligible:
            receipt = {"status": "monitor_only" if config_ok else "invalid_research_settings", "job_id": None}
        else:
            receipt = queue.offer_event(job, trigger, extended=extended, cooldown_minutes=config["cooldown_minutes"],
                                        limits=config["budget"])
            if extended and receipt["status"] in {"usage_backoff", "local_budget", "optional_budget", "scheduled_priority", "cooldown",
                                                   "daily_limit", "pending", "too_late"}:
                queue.defer_signal(job, trigger, receipt["status"])
        _record_trigger(journal, job, trigger, receipt)
        statuses[receipt["status"]] = statuses.get(receipt["status"], 0) + 1
        if receipt["status"] == "queued":
            admitted = receipt["job_id"]
    return {"persisted": True, "status": "sampled_partial" if missing_latest else "sampled",
            "market_session": window.name, "trading_day": window.trading_day.isoformat(),
            "bars_received": saved["valid"], "bars_saved": saved["inserted"],
            "bars_duplicate": saved["duplicate"], "bar_conflicts": saved["conflict"],
            "latest_bar_symbols": len(current_symbols), "coverage": data["coverage"],
            "cohort_index": selection["cohort_index"], "cohort_count": selection["cohort_count"],
            "positions": marks, "forecast_outcomes_saved": len(outcomes["assessments"]),
            "event_dispositions": statuses, "queued_event": admitted, "source_gaps": unavailable,
            "roster": roster.source, "errors": data["errors"]}
