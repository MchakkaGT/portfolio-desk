"""Local settings and the deterministic overnight checkpoint."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .intraday_store import IntradayStore
from .market_sessions import EASTERN, market_window, regular_close
from .paper_decisions import DecisionJournal
from .paper_mcp import require_plain_path
from .research import dashboard_ready, list_research


DEFAULT_THRESHOLDS = {"min_move_pct": 1.2, "min_relative_move_pp": .65,
                      "min_relative_volume": 2.0, "min_volatility_multiple": 2.0}
DEFAULT_RESEARCH = {"total": 6, "optional": 2, "window_seconds": 18000}


def settings(directory):
    """Read the optional ignored JSON config without guessing malformed values."""
    path = Path(directory) / "intraday-settings.json"
    require_plain_path(path)
    try:
        with path.open("rb") as file:
            raw = file.read(4097)
    except FileNotFoundError:
        raw = b"{}"
    if len(raw) > 4096:
        raise ValueError("Intraday settings exceed 4 KB.")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.keys() - {"extended_thresholds", "research_budget", "cooldown_minutes"}:
        raise ValueError("Unrecognized intraday settings.")
    thresholds = data.get("extended_thresholds", {})
    budget = data.get("research_budget", {})
    cooldown = data.get("cooldown_minutes", 30)
    if not isinstance(thresholds, dict) or thresholds.keys() - DEFAULT_THRESHOLDS.keys():
        raise ValueError("Unrecognized extended-hours thresholds.")
    thresholds = {**DEFAULT_THRESHOLDS, **thresholds}
    floors = {"min_move_pct": .8, "min_relative_move_pp": .45,
              "min_relative_volume": 1.75, "min_volatility_multiple": 1.5}
    if any(type(value) not in {int, float} or not floors[key] <= value <= 25
           for key, value in thresholds.items()):
        raise ValueError("Extended-hours thresholds are outside the supported range.")
    if not isinstance(budget, dict) or budget.keys() - {"total", "optional"}:
        raise ValueError("Unrecognized research budget settings.")
    budget = {**DEFAULT_RESEARCH, **budget}
    if (type(budget["total"]) is not int or type(budget["optional"]) is not int
            or not 1 <= budget["total"] <= 12 or not 0 <= budget["optional"] <= min(4, budget["total"] - 1)):
        raise ValueError("Use 1–12 total and 0–4 optional model calls with room for scheduled research.")
    if type(cooldown) is not int or not 30 <= cooldown <= 240:
        raise ValueError("The optional research cooldown must be between 30 and 240 minutes.")
    return {"thresholds": thresholds, "budget": budget, "cooldown_minutes": cooldown}


def run_checkpoint(queue, job, directory):
    """Summarize what was actually recorded by 1 a.m. without broker or AI access."""
    queue.check(job)
    due = datetime.fromisoformat(job["scheduled"])
    window = market_window(due)
    if window is None or window.name != "overnight":
        return {"persisted": True, "checkpoint": "market_closed"}
    for filename in ("intraday.sqlite3", "paper-decisions.sqlite3", "research.sqlite3"):
        require_plain_path(directory / filename)
    archive = IntradayStore(directory / "intraday.sqlite3")
    spy = archive.bars("SPY", start=window.start, end=due, known_at=due, limit=96)
    move = round((float(spy[-1]["close"]) / float(spy[0]["open"]) - 1) * 100, 4) if spy else None
    coverage = archive.coverage_between(window.start, due)
    journal = DecisionJournal(directory / "paper-decisions.sqlite3")
    prior_day = window.start.date()
    close = regular_close(prior_day)
    reference = datetime.combine(prior_day, close, EASTERN) if close else window.start
    signals = journal.intraday_signals(reference, due)
    deferred = queue.deferred_signals(now=due)
    tickers = list(dict.fromkeys([row["ticker"] for row in signals] + [row["ticker"] for row in deferred]))[:8]
    news = []
    for item in list_research(path=directory / "research.sqlite3"):
        if item.get("kind") not in {"news", "earnings"} or not item.get("saved_at"):
            continue
        stored = datetime.fromisoformat(item["saved_at"])
        if reference <= stored <= due and dashboard_ready(item):
            news.append({key: item[key] for key in ("id", "ticker", "kind", "title")})
        if len(news) == 6:
            break
    return {"persisted": True, "checkpoint": "local_summary", "as_of": due.isoformat(),
            "trading_day": window.trading_day.isoformat(), "probes_with_data": coverage,
            "spy_observed_bars": len(spy), "spy_observed_move_pct": move,
            "signals": signals[:12], "deferred_count": len(deferred), "next_review_tickers": tickers,
            "verified_briefs": news, "model_calls": 0,
            "summary": "Material signals are available for follow-up." if signals or news else
                       "No material signal was recorded in the observed window." if coverage else
                       "No overnight market samples were available for this checkpoint."}


def latest_checkpoint(directory):
    path = Path(directory).absolute() / "automation.sqlite3"
    if not path.is_file():
        return None
    require_plain_path(path)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        row = db.execute("SELECT output FROM jobs WHERE workflow='overnight_checkpoint' AND state='completed' "
                         "ORDER BY scheduled DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row and row[0] else None
