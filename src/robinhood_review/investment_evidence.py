"""Enrich shortlisted research with deterministic, versioned financial evidence."""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from .codex_mcp import CodexMcpError
from .fundamental_evidence import financial_context
from .intraday_store import IntradayStore
from .market import daily_bars
from .market_sessions import EASTERN, in_regular_session
from .option_research import earnings_options_context
from .paper_policy import ANALYSIS_VERSION, historical_scenarios, swing_scenarios
from .portfolio_risk import portfolio_context
from .signal_evidence import analyze_history


BASELINE_VERSION = "market-and-earnings-v3@217db97"
RECENT_INTRADAY_AGE = timedelta(minutes=10)


def intraday_context(archive, ticker, now):
    bars = archive.bars(ticker, end=now, known_at=now, limit=18)
    if not bars:
        return {"status": "unavailable", "bars": 0}
    session = bars[-1].get("market_session")
    day = bars[-1].get("trading_day")
    if session:
        bars = [row for row in bars if row.get("market_session") == session and row.get("trading_day") == day]
    else:
        bars = [row for row in bars if datetime.fromisoformat(row["start_at"]).astimezone(EASTERN).date() == now.astimezone(EASTERN).date()]
    last = datetime.fromisoformat(bars[-1]["completed_at"])
    age = (now - last).total_seconds()
    if not 0 <= age <= 1800:
        return {"status": "stale", "bars": len(bars), "last_completed_at": last.isoformat(), "age_seconds": age}
    volume = sum(row["volume"] for row in bars)
    typical = (sum((float(row["high"]) + float(row["low"]) + float(row["close"])) / 3 * row["volume"] for row in bars)
               / volume if volume else None)
    close = float(bars[-1]["close"])
    result = {"status": "observed", "bars": len(bars), "market_session": session, "last_completed_at": last.isoformat(),
              "age_seconds": age, "freshness": "recent" if age <= RECENT_INTRADAY_AGE.total_seconds() else "delayed",
              "observed_window_start": bars[0]["start_at"], "volume": volume,
              "bar_typical_price_volume_weighted_mean": typical,
              "close_distance_from_volume_weighted_mean_pct": (close / typical - 1) * 100 if typical else None,
              "source": "Persisted official five-minute observations",
              "limitations": "The available observed window can have gaps. The weighted typical-bar price is an approximation for that window. "
                              "For delayed observations, its price and returns describe earlier conditions and require a current quote comparison."}
    for n in (3, 12):
        rows = bars[-n:]
        if len(rows) != n:
            continue
        first = datetime.fromisoformat(rows[0]["start_at"])
        if last - first == timedelta(minutes=5 * n):
            result[f"return_{n * 5}m_pct"] = (close / float(rows[0]["open"]) - 1) * 100
    return result


def news_context(briefs, ticker, now):
    sources = {}
    known = []
    for brief in briefs:
        if brief.get("ticker") != ticker or not brief.get("saved_at"):
            continue
        saved_at = datetime.fromisoformat(brief["saved_at"])
        if saved_at > now or now - saved_at > timedelta(days=7):
            continue
        known.append({"kind": brief["kind"], "event_date": brief.get("event_date"), "title": brief["title"][:240]})
        for source in brief.get("sources", []):
            if source.get("role") != "independent":
                continue
            host = urlsplit(source["url"]).hostname
            sources.setdefault(host, source.get("stance") or "unclassified")
    return {"known_briefs": known[:5], "independent_publishers": len(sources),
            "source_stance_counts": {stance: list(sources.values()).count(stance) for stance in sorted(set(sources.values()))},
            "interpretation": "Counts describe attributed published views. They are not sentiment probabilities or expected returns."}


def _fallback_history(row):
    return [{"date": bar["date"], "close": bar["close"], "benchmark_close": bar["benchmark_close"]}
            for bar in row.get("history", []) if all(key in bar for key in ("date", "close", "benchmark_close"))]


def enrich(queue, job, directory, client, rows, book, run, *, now, deadline, briefs):
    """Persist new evidence before the AI sees it, leaving baseline execution scenarios intact."""
    from .job_workflows import WorkflowError

    input_status = {}

    def read(tool, params):
        if monotonic() + getattr(client, "timeout", 20) + 8 >= deadline:
            input_status[tool] = "enrichment_time_budget_exhausted"
            return {}
        try:
            result = client.call(tool, params)
            input_status[tool] = "response_received" if result.get("results") else "empty_provider_response"
            return result
        except (CodexMcpError, WorkflowError):
            input_status[tool] = "read_dependency_unavailable"
            return {}

    state = book.summary()
    position_symbols = [row["instrument"]["symbol"] for row in state["open_positions"]]
    symbols = list(dict.fromkeys([*rows, *position_symbols, "SPY"]))
    histories = {}
    start = now.astimezone(EASTERN).date() - timedelta(days=550)
    for i in range(0, len(symbols), 10):
        if monotonic() + getattr(client, "timeout", 20) + 8 >= deadline:
            break
        try:
            for symbol, bars in daily_bars(client, symbols[i:i + 10], start).items():
                histories[symbol] = [bar for bar in bars if datetime.fromisoformat(bar["timestamp"]) <= now][-252:]
        except (CodexMcpError, WorkflowError, ValueError, KeyError, ArithmeticError):
            continue
    raw_financials = read("get_financials", {"symbols": list(rows), "period": "quarterly", "limit": 8})
    raw_ratings = read("get_equity_analyst_ratings", {"symbols": list(rows)})
    financials = {item["symbol"]: item["financials"] for item in raw_financials.get("results") or []
                  if item and item.get("financials")}
    ratings = {item["symbol"]: item["ratings"] for item in raw_ratings.get("results") or [] if item and item.get("ratings")}
    # Optional option reads follow the core stock history and fundamentals and
    # share their remaining deadline. They never veto a shares alternative.
    options = earnings_options_context(client, rows, now=now, deadline=deadline, check=lambda: queue.check(job))
    spy = {bar["date"]: bar["close"] for bar in histories.get("SPY", [])}
    archive = IntradayStore(Path(directory) / "intraday.sqlite3")
    sectors = {symbol: row.get("fundamentals", {}).get("sector") for symbol, row in rows.items()}
    for ticker, row in rows.items():
        history = [{**bar, "benchmark_close": spy[bar["date"]]} for bar in histories.get(ticker, []) if bar["date"] in spy]
        if not history:
            history = _fallback_history(row)
        costs_bps = 10 if in_regular_session(now) else 30
        try:
            signal = analyze_history(history, as_of=now, costs_bps=costs_bps)
        except (ValueError, KeyError, ArithmeticError):
            signal = {"status": "unavailable", "version": "signal-evidence-shadow-v1",
                      "reason": "invalid_or_incomplete_completed_history"}
        financial = financial_context(financials.get(ticker), row.get("fundamentals"), ratings.get(ticker), as_of=now)
        financial["input_status"] = dict(input_status)
        financial["input_status"]["daily_history"] = "official_completed_history" if ticker in histories else "shortlist_fallback"
        risk = portfolio_context(histories, state["open_positions"], equity=state["equity"],
                                 candidate=ticker, candidate_sector=sectors.get(ticker), sectors=sectors, as_of=now)
        risk["hypothesis"] = "A $500 underlying-share allocation. Option delta and nonlinear risk require separate analysis."
        earnings = row.get("trade_kind") == "earnings"
        reference = {"version": BASELINE_VERSION, "scenario_source": "unchanged historical earnings reactions" if earnings
                     else "unchanged unconditional historical returns"}
        try:
            if earnings:
                reactions, scenarios = historical_scenarios(row["earnings_analysis"]["earnings_history"])
                n = len(reactions)
                signal["event_horizon_limitation"] = "Three-session regime evidence is not a matched earnings-event or options backtest."
            else:
                scenarios, n = swing_scenarios(row["history"])
            reference.update(samples=n, weighted_gross_move_pct=sum(float(item["move_pct"]) * float(item["weight"])
                                                                   for item in scenarios))
        except (ValueError, KeyError, ArithmeticError):
            reference.update(samples=0, weighted_gross_move_pct=None)
        evidence = {"version": ANALYSIS_VERSION, "baseline": reference,
                    "signal": signal, "financial": financial, "portfolio": risk,
                    "intraday": intraday_context(archive, ticker, now), "news": news_context(briefs, ticker, now),
                    "options": options[ticker],
                    "comparison": {"mode": "shadow", "execution_scenarios": "baseline",
                                   "promotion": "Conditional historical evidence requires forward review before changing execution rules."}}
        run.record("quantitative_evidence", ticker, "research", "accepted", "versioned_evidence_recorded", ticker=ticker,
                   evidence=evidence)
        conditional = signal.get("conditional") or {}
        interval = conditional.get("mean_net_return_interval_95_pct")
        enough = conditional.get("eligible") is True
        supported = enough and interval is not None and interval[0] > 0
        run.record("shadow_signal_evaluation", ticker, "research",
                   "accepted" if supported else "rejected" if enough else "unavailable",
                   "conditional_positive_interval" if supported else "conditional_edge_uncertain" if enough else "insufficient_comparable_history",
                   ticker=ticker, category="research", threshold={"minimum_comparable_windows": 20,
                                                               "lower_descriptive_mean_interval_above_pct": 0},
                   evidence={"analysis_version": ANALYSIS_VERSION, "mode": "shadow",
                             "baseline_gross_move_pct": reference.get("weighted_gross_move_pct"),
                             "conditional_samples": conditional.get("sample_size"),
                             "conditional_net_mean_pct": conditional.get("mean_net_return_pct"),
                             "conditional_interval_pct": interval,
                             "conditional_tail_10_pct": conditional.get("expected_shortfall_10_pct")})
        row["investment_evidence"] = evidence
    return {"version": ANALYSIS_VERSION, "baseline": BASELINE_VERSION, "mode": "shadow_comparison",
            "finalists": len(rows), "daily_history_symbols": len(histories),
            "financials_available": sum(row["investment_evidence"]["financial"]["reported_periods"] > 0 for row in rows.values()),
            "analyst_context_available": sum(row["investment_evidence"]["financial"]["analyst_context"] is not None for row in rows.values())}


def selected_portfolio_context(evidence, strategy):
    context = (evidence or {}).get("portfolio")
    if not context or strategy == "shares":
        return context
    context = deepcopy(context)
    context["candidate_kind"] = "option"
    context["after"].update(daily_volatility_pct=None, historical_cvar_95_loss_pct=None, cvar_tail_samples=0)
    context["marginal_daily_volatility_pp"] = None
    context["warnings"].append({"code": "candidate_option_delta_unmodeled",
                                "message": "Underlying-share history does not quantify option delta or nonlinear risk."})
    return context


def public_context(evidence):
    """The analyst gets public research and aggregate virtual-risk findings."""
    if not evidence:
        return None
    portfolio = evidence["portfolio"]
    portfolio_evidence = {
        key: portfolio[key] for key in ("mode", "version", "hypothesis", "before", "after", "marginal_daily_volatility_pp")
        if key in portfolio}
    portfolio_evidence["warning_codes"] = [warning["code"] for warning in portfolio.get("warnings", [])]
    exposure = portfolio.get("exposure") or {}
    portfolio_evidence.update(sector_allocation_before_pct=exposure.get("before_sector_weights_pct"),
                              sector_allocation_after_pct=exposure.get("after_sector_weights_pct"),
                              candidate_symbol_allocation_after_pct=exposure.get("candidate_symbol_after_pct"))
    portfolio_evidence["largest_observed_pair_correlation"] = max(
        (pair["raw_correlation"] for pair in portfolio.get("correlations", []) if pair["raw_correlation"] is not None),
        default=None)
    return {**evidence, "portfolio": portfolio_evidence}
