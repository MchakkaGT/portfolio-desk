"""Audit the market screen and route supported setups to the guarded paper book."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from math import isfinite
import os
import sqlite3
from subprocess import TimeoutExpired
from time import monotonic

from .__main__ import account_for, pages
from .codex_mcp import CodexMcpError
from .job_workflows import (FORECAST_CONTRACT, WorkflowError, _paper_entry, _submit_paper_prediction, _watchlist,
                            audit_briefs, preview_calendar_days, research_context)
from .jobs import EVENT_MAX_AGE
from .market import EASTERN, EXTENDED_SLIPPAGE_BPS, ExtendedQuoteError, displayed_equity_quote, stock_analysis
from .market_sessions import in_regular_session, market_window
from .paper_decisions import DecisionJournal, assess_due
from .paper_discovery import discover, load_roster
from .paper_mcp import require_plain_path
from .paper_policy import (ANALYSIS_VERSION, BROAD_POLICY, EXTENDED_POLICY, INTRADAY_POLICY, MIN_SWING_SAMPLES, MODEL, SLIPPAGE_BPS,
                           SWING_SESSIONS, event_window, forecast_entry_guard, historical_scenarios,
                           swing_scenarios, swing_window)
from .paper_sizing import CONCENTRATION_WARNING_PCT, VERSION as SIZING_VERSION, SizingError, size_entry
from .decision_policy import BASELINE as JUDGMENT_BASELINE, DECISIVE_FACTORS, VERSION as JUDGMENT_VERSION, decision_economics, quote_costs
from .practice import enter, fresh_quote, midpoint, require_fresh_quote
from .research import dashboard_ready, list_research, save_research


class RunJournal:
    def __init__(self, journal, job, *, policy=BROAD_POLICY):
        self.journal, self.job, self.policy = journal, job, policy

    def record(self, stage, key, source, disposition, code, *, ticker=None, evidence=None,
               message=None, category="research", threshold=None, observed=None, **forecast):
        reason = {"code": code, "message": message or code.replace("_", " "), "category": category}
        if threshold is not None:
            reason["threshold"] = threshold
        if observed is not None:
            reason["observed"] = observed
        return self.journal.record(
            self.job["id"], f"attempt:{self.job.get('attempt', 1)}:{stage}:{key}", stage=stage, source=source,
            disposition=disposition, reasons=[reason], ticker=ticker, policy=self.policy, model=MODEL,
            evidence=evidence, **forecast,
        )


def _source(item):
    return item["sources"][0] if len(item["sources"]) == 1 else "combined"


def _catalog(client, run, now, prior, watchlist, *, ticker_filter=None):
    recent = now.date() - timedelta(days=7)
    news = [brief for brief in prior if brief["kind"] == "news" and brief.get("ticker")
            and recent.isoformat() <= (brief.get("event_date") or "") <= now.date().isoformat()
            and dashboard_ready(brief)]
    try:
        account = account_for(client, None)
        positions = pages(client, "get_equity_positions", {"account_number": account["account_number"]}, "positions", "next")
        held = list(dict.fromkeys(row["symbol"] for row in positions if row.get("symbol") and row.get("type") != "empty"))
    except CodexMcpError as exc:
        run.record("discovery_source", "holdings", "holding", "unavailable", "source_unavailable",
                   category="missing_data", message=str(exc))
        held = []
    try:
        calendar = client.call("get_earnings_calendar", {
            "start_date": now.date().isoformat(), "days": preview_calendar_days(now.date()), "filter": "high_market_cap",
        }).get("results") or []
    except CodexMcpError as exc:
        run.record("discovery_source", "calendar", "earnings", "unavailable", "source_unavailable",
                   category="missing_data", message=str(exc))
        calendar = []
    pending, events = [], {}
    for i, row in enumerate(calendar):
        if not isinstance(row, dict) or not row.get("symbol"):
            continue
        ticker, report = row["symbol"], row.get("report") or {}
        if ticker_filter is not None and ticker != ticker_filter:
            continue
        public = {"report": {key: report.get(key) for key in ("date", "timing", "verified")},
                  "expected_eps": (row.get("eps") or {}).get("estimate")}
        reason, status, message = "event_window_open", "accepted", "The confirmed release is still ahead."
        try:
            if (row.get("eps") or {}).get("actual") is not None:
                raise ValueError("The broker already shows a reported result.")
            window = event_window(report, now)
        except (ValueError, KeyError, TypeError) as exc:
            reason, status, message = "event_window_unavailable", "skipped", str(exc)
        else:
            pending.append(row)
            events.setdefault(ticker, {"window": window, "report": report, "public": public})
        run.record("calendar", str(i), "earnings", status, reason, ticker=ticker, message=message,
                   category="schedule", observed=public,
                   threshold={"lookahead_days": preview_calendar_days(now.date()) - 1, "requires_issuer_verification": True})
    return held, watchlist, news, pending, events


def _screen_records(run, discovery):
    selected = {item["symbol"] for item in discovery["shortlist"]}
    counts = {"ranked": "skipped", "filtered": "rejected", "unavailable": "unavailable",
              "not_attempted": "skipped"}
    for item in discovery["records"]:
        ticker = item["symbol"]
        chosen = ticker in selected
        code = "deep_research_shortlist" if chosen else item["reason"] or "below_research_priority"
        category = {"filtered": "weak_signal", "ranked": "capacity", "unavailable": "missing_data",
                    "not_attempted": "capacity"}[item["status"]]
        run.record("quantitative_screen", ticker, _source(item), "accepted" if chosen else counts[item["status"]],
                   code, ticker=ticker, category="research" if chosen else category,
                   evidence=item, threshold=discovery.get("criteria"),
                   observed={"rank": item["rank"], "score": item["score"]})


def _finalists(run, client, discovery, events, now, *, extended=False):
    result = {}
    for item in discovery["shortlist"]:
        ticker, source = item["symbol"], _source(item)
        row = {**item, "trade_kind": "market", "allowed_strategies": ["shares", "pass"]}
        event = None if extended else events.get(ticker)
        try:
            if not item.get("fundamentals") or not item.get("technical"):
                raise ValueError("Official current fundamentals or completed technical inputs are missing.")
            if event:
                analysis = stock_analysis(client, ticker, now=now)
                reactions, _ = historical_scenarios(analysis["earnings_history"])
                row.update(trade_kind="earnings", allowed_strategies=["shares", "call", "put", "pass"],
                           date=event["report"]["date"], timing=event["report"]["timing"], window=event["window"],
                           earnings_analysis=analysis, historical_reactions=reactions)
            else:
                scenarios, n = swing_scenarios(item["history"])
                row.update(window=swing_window(now, extended=extended), scenarios=scenarios, scenario_count=n)
        except (CodexMcpError, ValueError, KeyError, ArithmeticError) as exc:
            run.record("research_readiness", ticker, source, "unavailable", "research_inputs_unavailable",
                       ticker=ticker, category="missing_data", message=str(exc),
                       threshold={"minimum_swing_samples": MIN_SWING_SAMPLES, "minimum_earnings_reactions": 4,
                                  "both_move_directions": True})
            continue
        run.record("research_readiness", ticker, source, "accepted", "research_inputs_available",
                   ticker=ticker, evidence={"trade_kind": row["trade_kind"], "window": row["window"],
                                           "sources": row["sources"]})
        result[ticker] = row
    return result


def _research_inputs(rows, news):
    from .investment_evidence import public_context

    by_symbol = {}
    for brief in news:
        by_symbol.setdefault(brief["ticker"], []).append(brief)
    inputs = []
    for ticker, row in rows.items():
        inputs.append({"ticker": ticker, "allowed_strategies": row["allowed_strategies"],
                       "forecast_contract": FORECAST_CONTRACT,
                       "forecast_horizon": row["window"]["exit_after"], "trade_kind": row["trade_kind"],
                       "calendar": {"date": row["date"], "timing": row["timing"]} if row["trade_kind"] == "earnings" else None,
                       "discovery_metrics": row["metrics"], "technicals": row["technical"], "fundamentals": row["fundamentals"],
                       "discovery_sources": [source for source in row["sources"] if source not in {"holding", "watchlist"}],
                       "events": row["events"],
                       "previous_session_reference": row["reference"],
                       "forecast_reference": row.get("forecast_reference"),
                       "decision_costs": quote_costs(row.get("forecast_reference")),
                       "historical_earnings_moves": row.get("historical_reactions"),
                       "investment_evidence": public_context(row.get("investment_evidence")),
                       "company_news": [{key: brief.get(key) for key in ("event_date", "title", "summary", "sources")}
                                        for brief in by_symbol.get(ticker, [])[:2]]})
    return inputs


def _forecast_observation(quote, *, bid_as_of=None, ask_as_of=None):
    """Keep the displayed spread for audits; its midpoint is not an executable fill."""
    proof = quote.get("extended_market") or {}
    return {"price": midpoint(quote), "price_basis": "displayed_bid_ask_midpoint",
            "bid": quote["bid"], "ask": quote["ask"],
            "bid_as_of": bid_as_of or proof.get("bid_as_of") or quote.get("bid_as_of"),
            "ask_as_of": ask_as_of or proof.get("ask_as_of") or quote.get("ask_as_of"),
            "as_of": quote["as_of"], "source": quote["source"],
            "session": proof.get("session") or market_window(datetime.fromisoformat(quote["as_of"])).name}


def _capture_forecast_inputs(rows, client, *, extended=False):
    symbols = list(dict.fromkeys([*rows, "SPY"]))
    if extended:
        observed = {}
        for ticker in symbols:
            try:
                quote = fresh_quote(client, {"kind": "stock", "symbol": ticker}, allow_extended=True)
                observed[ticker] = _forecast_observation(quote)
            except (ValueError, CodexMcpError, ArithmeticError, TypeError):
                continue
        for ticker, row in rows.items():
            row["forecast_reference"] = observed.get(ticker)
        return observed.get("SPY")
    try:
        response = client.call("get_equity_quotes", {"symbols": symbols})
    except CodexMcpError:
        return None
    observed = {}
    for row in response.get("results") or []:
        ticker = ((row or {}).get("quote") or {}).get("symbol")
        if ticker not in symbols or not (quote := displayed_equity_quote(row, ticker)):
            continue
        try:
            require_fresh_quote(quote)
            raw = row["quote"]
            observed[ticker] = _forecast_observation(quote, bid_as_of=raw.get("venue_bid_time"),
                                                    ask_as_of=raw.get("venue_ask_time"))
        except (ValueError, ArithmeticError, TypeError):
            continue
    for ticker, row in rows.items():
        row["forecast_reference"] = observed.get(ticker)
    return observed.get("SPY")


def assessment_forecast_values(raw, *, require_complete=True):
    """Validate declared judgment estimates independently of actions and quotes.

    Used by live assessments and isolated comparison arms. It never supplies a
    fallback forecast or turns an uncertain prediction into an order proposal.
    """
    direction, expected, confidence = (raw.get(k) for k in ("direction", "expected_underlying_pct", "confidence"))
    if direction is None and expected is None and confidence is None:
        raise ValueError("Forecast was not declared.")
    if (not isinstance(direction, str) or direction not in {"up", "down", "flat"} or type(expected) not in (int, float)
            or type(confidence) not in (int, float) or not isfinite(expected) or not isfinite(confidence)):
        raise ValueError("Forecast direction, mean and confidence must be finite numeric estimates.")
    if (not -100 < expected < 1000 or not 0 <= confidence <= 1
            or direction != ("up" if expected > .25 else "down" if expected < -.25 else "flat")):
        raise ValueError("Forecast direction must agree with its signed mean and confidence must be a probability.")
    declared = {"direction": direction, "expected_return_pct": expected, "confidence": confidence}
    enriched = any(key in raw for key in ("expected_return_range_pct", "probability_up", "probability_basis",
                                         "uncertainty", "evidence_basis"))
    if require_complete or enriched:
        interval, up = raw.get("expected_return_range_pct"), raw.get("probability_up")
        if not isinstance(interval, dict) or set(interval) != {"low", "high", "coverage"}:
            raise ValueError("Forecast needs a bounded return interval and its stated coverage.")
        low, high, coverage = (interval[k] for k in ("low", "high", "coverage"))
        if (any(type(x) not in (int, float) or not isfinite(x) for x in (low, high, coverage, up))
                or not -100 <= low <= expected <= high or not low < high or not 0 < coverage < 1
                or not 0 <= up <= 1 or direction == "up" and abs(confidence - up) > 1e-6
                or direction != "up" and confidence + up > 1 + 1e-6):
            raise ValueError("Forecast interval or category probabilities are inconsistent.")
        if (any(not isinstance(raw.get(k), str) or not raw[k].strip() or len(raw[k]) > 1200
                for k in ("probability_basis", "uncertainty"))
                or not isinstance(raw.get("evidence_basis"), list) or not 1 <= len(raw["evidence_basis"]) <= 8
                or any(not isinstance(x, str) or not x.strip() or len(x) > 1200 for x in raw["evidence_basis"])):
            raise ValueError("Forecast needs contemporaneous evidence, a probability basis and explicit uncertainty.")
        declared.update(expected_return_range_pct=interval, probability_up=up,
                        probability_basis=raw["probability_basis"], uncertainty=raw["uncertainty"],
                        evidence_basis=raw["evidence_basis"])
    return declared


def _assessment_forecast(raw, row, benchmark, *, require_complete=False):
    horizon = row["window"]["exit_after"]
    observed = row.get("forecast_reference")
    decision_at = datetime.now(timezone.utc)
    try:
        age = decision_at - datetime.fromisoformat(observed["as_of"])
        price = Decimal(str(observed["price"]))
        if (not price.is_finite() or price <= 0 or decision_at >= datetime.fromisoformat(horizon)
                or not timedelta(0) <= age <= timedelta(seconds=415)):
            return {}, "quote_unavailable"
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return {}, "quote_unavailable"
    try:
        declared = assessment_forecast_values(raw, require_complete=require_complete)
    except ValueError:
        return {}, "not_declared" if all(raw.get(k) is None for k in
                                         ("direction", "expected_underlying_pct", "confidence")) else "invalid"
    forecast = {"horizon_at": horizon, "reference_price": observed["price"], "reference_as_of": observed["as_of"],
                "decision_at": decision_at,
                "forecast": declared}
    if benchmark:
        at = datetime.fromisoformat(benchmark["as_of"])
        if timedelta(0) <= decision_at - at <= timedelta(seconds=415):
            forecast.update(benchmark_price=benchmark["price"], benchmark_as_of=benchmark["as_of"])
    return forecast, "recorded"


def _forecast_request_excerpt(raw):
    """Retain malformed returned values as bounded JSON-safe evidence, not predictions."""
    def excerpt(value, limit):
        if value is None:
            return None
        value = str(value)[:limit]
        while len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > limit:
            value = value[:max(0, len(value) // 2)]
        return value

    result = {"direction": excerpt(raw.get("direction"), 40),
              "expected_return_pct": excerpt(raw.get("expected_underlying_pct"), 80),
              "confidence": excerpt(raw.get("confidence"), 80),
              "probability_up": excerpt(raw.get("probability_up"), 80)}
    interval = raw.get("expected_return_range_pct")
    result["expected_return_range_pct"] = ({key: excerpt(interval.get(key), 80) for key in ("low", "high", "coverage")}
                                           if isinstance(interval, dict) else excerpt(interval, 240))
    for key in ("probability_basis", "uncertainty", "forecast_unavailable_reason"):
        result[key] = excerpt(raw.get(key), 400)
    evidence = raw.get("evidence_basis")
    result["evidence_basis"] = ([excerpt(item, 240) for item in evidence[:8]]
                                if isinstance(evidence, list) else excerpt(evidence, 240))
    return result


def _choose(run, rows, data, reviewed, benchmark, occupied):
    accepted_briefs = {}
    for event, brief in reviewed:
        accepted_briefs.setdefault(brief["ticker"], []).append((event, brief))
    proposals = {}
    for i, raw in enumerate(data["decisions"]):
        choice = raw if isinstance(raw, dict) else {}
        ticker = choice.get("ticker")
        if isinstance(ticker, str) and ticker in rows and ticker not in proposals:
            proposals[ticker] = choice
        else:
            run.record("analyst_response", str(i), "research", "rejected", "unexpected_or_duplicate_proposal",
                       ticker=ticker if isinstance(ticker, str) and ticker in rows else None)
    entries = []
    for ticker, row in rows.items():
        choice = proposals.get(ticker)
        if choice is None:
            run.record("analyst", ticker, _source(row), "unavailable", "model_omitted_ticker",
                       ticker=ticker, category="missing_data")
            continue
        strategy = choice.get("strategy")
        candidate_briefs = accepted_briefs.get(ticker, [])
        brief = next((brief for event, brief in candidate_briefs
                      if ((row["trade_kind"] == "earnings" and brief["kind"] == "earnings" and event == "preview")
                          or (row["trade_kind"] == "market" and brief["kind"] in {"news", "thesis"}))), None)
        strict_forecast = data.get("forecast_contract") == FORECAST_CONTRACT
        forecast, forecast_status = _assessment_forecast(choice, row, benchmark, require_complete=strict_forecast)
        validation_error = None
        if strict_forecast and forecast_status in {"invalid", "not_declared"}:
            try:
                assessment_forecast_values(choice)
            except ValueError as exc:
                validation_error = str(exc)[:400]
        disposition, code, category = "accepted", "model_proposed_entry", "research"
        assessment = choice.get("trade_assessment")
        assessment_fields = ("decisive_factor", "net_edge_rationale", "downside_and_mitigation",
                             "smaller_position_vs_cash", "reconsider_when")
        assessment_valid = isinstance(assessment, dict) and all(
            isinstance(assessment.get(key), str) and assessment[key].strip() for key in assessment_fields)
        assessment_valid = assessment_valid and assessment["decisive_factor"] in DECISIVE_FACTORS
        if strict_forecast and forecast_status != "recorded":
            disposition, category = "unavailable", "missing_data" if forecast_status == "quote_unavailable" else "validation"
            code = "forecast_reference_unavailable" if forecast_status == "quote_unavailable" else "forecast_contract_incomplete"
        elif data.get("judgment_version") == JUDGMENT_VERSION and not assessment_valid:
            disposition, code, category = "unavailable", "trade_assessment_incomplete", "validation"
        elif strategy == "pass":
            model_reason = choice.get("reason")
            code = model_reason if model_reason in {"weak_signal", "conflicting_evidence", "risk",
                                                   "missing_data", "stale_information"} else "model_pass"
            disposition, category = "rejected", code if code in {"risk", "missing_data", "stale_information"} else "weak_signal"
        elif strategy not in row["allowed_strategies"]:
            disposition, code, category = "rejected", "unsupported_strategy", "risk"
        elif not brief or not all(isinstance(choice.get(key), str) and choice[key].strip()
                                  for key in ("thesis", "alternative", "invalidation", "rationale")):
            disposition, code, category = "rejected", "insufficient_corroborated_thesis", "research"
        elif forecast_status != "recorded" or choice["direction"] != ("down" if strategy == "put" else "up"):
            disposition, code, category = "rejected", "actionable_forecast_unavailable", "missing_data"
        elif ticker in occupied:
            disposition, code, category = "skipped", "existing_position", "risk"
        else:
            entries.append((ticker, {**choice, "judgment_version": data.get("judgment_version", "legacy"),
                                    "reference_price": forecast["reference_price"],
                                    "reference_as_of": forecast["reference_as_of"]}, brief, row))
        evidence = {key: choice[key][:1200] for key in ("rationale", "thesis", "alternative", "invalidation")
                    if isinstance(choice.get(key), str)}
        raw_allocation = choice.get("allocation")
        if isinstance(raw_allocation, dict):
            evidence["proposed_allocation"] = {k: str(raw_allocation[k])[:1200] for k in ("cash_pct", "rationale", "downside") if k in raw_allocation}
        if isinstance(assessment, dict):
            evidence["trade_assessment"] = {k: str(assessment[k])[:1200] for k in
                ("decisive_factor", "net_edge_rationale", "downside_and_mitigation",
                 "smaller_position_vs_cash", "reconsider_when") if k in assessment}
        economics = decision_economics(choice, row.get("forecast_reference"))
        evidence["decision_economics"] = economics
        evidence["judgment_version"] = data.get("judgment_version", "legacy")
        evidence["judgment_baseline"] = JUDGMENT_BASELINE
        evidence.update(sizing_version=SIZING_VERSION, strategy=strategy if isinstance(strategy, str) else None, forecast_status=forecast_status,
                        forecast_contract=FORECAST_CONTRACT if strict_forecast else "legacy-optional",
                        calibration_status="unvalidated_subjective_estimate" if strict_forecast else "unknown",
                        model_reason=choice.get("reason") if isinstance(choice.get("reason"), str) else None,
                        forecast_validation_error=validation_error,
                        forecast_unavailable_reason=str(choice.get("forecast_unavailable_reason") or "")[:1200],
                        forecast_reference=row.get("forecast_reference"),
                        analysis_version=ANALYSIS_VERSION,
                        research_key=brief["key"] if brief else None, sources=row["sources"],
                        forecast_requested=_forecast_request_excerpt(choice))
        run.record("analyst", ticker, _source(row), disposition, code, ticker=ticker, category=category,
                   evidence=evidence, message=evidence.get("rationale"), **forecast)
    return entries


def _earnings_overlap(client, ticker, now, exit_at):
    response = client.call("get_earnings_results", {"symbol": ticker})
    if response.get("not_found") or not isinstance(response.get("results"), list) or not response["results"]:
        raise ValueError("The issuer earnings calendar could not be verified for the holding window.")
    for event in response["results"]:
        if not event or (event.get("eps") or {}).get("actual") is not None:
            continue
        report = event.get("report") or {}
        date = report.get("date")
        if date and now.date().isoformat() <= date <= exit_at.astimezone(EASTERN).date().isoformat():
            return report
    return None


def _swing_entry(book, client, job_id, choice, brief, row, *, policy=BROAD_POLICY, allow_extended=False):
    now = datetime.now(EASTERN)
    ticker = brief["ticker"]
    key = f"market:{ticker}:{now.date().isoformat()}"
    result = {"ticker": ticker, "strategy": "shares"}
    prior = book.find_prediction(key)
    if prior:
        return {**result, "status": "existing_prediction", "prediction_id": prior["id"],
                "reasons": ["This ticker already has a forecast for this session."]}
    window = row["window"]
    exit_at = datetime.fromisoformat(window["exit_after"])
    try:
        if _earnings_overlap(client, ticker, now, exit_at):
            return {**result, "status": "blocked", "reason_code": "earnings_overlap",
                    "reasons": ["An upcoming report falls within the market trade window."]}
        instrument = {"kind": "stock", "symbol": ticker}
        quote = fresh_quote(client, instrument, depth=True, allow_extended=allow_extended)
        slippage = EXTENDED_SLIPPAGE_BPS if allow_extended else SLIPPAGE_BPS
        sizing = size_entry(choice.get("allocation"), book.summary()["buying_power"], quote, slippage_bps=slippage)
        atr, last = (Decimal(str(row["technical"][key])) for key in ("atr_14", "last_close"))
        stop = min(Decimal(8), max(Decimal(2), 200 * atr / last)).quantize(Decimal(".01"))
        terms = {"quantity": sizing["quantity"], "max_loss": sizing["budget_usd"],
                 "fee_per_unit": "0", "slippage_bps": str(slippage), "scenarios": row["scenarios"],
                 "scenario_source": f"{row['scenario_count']} nonoverlapping completed {SWING_SESSIONS}-session returns",
                 "forecast_entry_guard": forecast_entry_guard(choice)}
        prediction = book.predict(
            {"opportunity_key": key, "scheduled_job_id": job_id, "symbol": ticker, "instrument": instrument,
             "strategy": "market swing shares", "model_version": policy,
             "judgment_version": choice.get("judgment_version", "legacy"), "direction": "up", "thesis": choice["thesis"],
             "horizon_days": (exit_at.astimezone(EASTERN).date() - now.date()).days,
             "exit_after": window["exit_after"], "max_loss_usd": sizing["budget_usd"], "reference_price": choice["reference_price"],
             "stop_loss_pct": str(stop), "take_profit_pct": str(2 * stop), "confidence": choice["confidence"],
             "expected_underlying_return_pct": str(choice["expected_underlying_pct"]),
             "exit_plan": "Close at the first scheduled check that reaches the stop, target, or the time exit.",
             "evidence": {"as_of": choice["reference_as_of"], "research_key": brief["key"], "sources": brief["sources"],
                          "analysis_version": ANALYSIS_VERSION, "judgment_version": choice.get("judgment_version", "legacy"),
                          "trade_assessment": choice.get("trade_assessment"), "sizing": sizing,
                          "portfolio_risk": row.get("investment_evidence", {}).get("portfolio"),
                          "invalidation": choice["invalidation"], "alternative": choice["alternative"], "model": MODEL,
                          "entry_deadline": window["entry_deadline"], "technicals": row["technical"],
                          "execution": terms, "discovery_sources": row["sources"]}}
        )
    except SizingError as exc:
        return {**result, "status": "blocked", "reason_code": exc.code, "reasons": [str(exc)]}
    except ExtendedQuoteError as exc:
        return {**result, "status": "market_data_unavailable", "reasons": [str(exc)], "validation_details": [exc.detail]}
    except (ValueError, CodexMcpError, KeyError, TypeError, ArithmeticError) as exc:
        return {**result, "status": "market_data_unavailable", "reasons": [str(exc)]}
    if prediction.get("scheduled_job_id") != job_id:
        return {**result, "status": "existing_prediction", "prediction_id": prediction["id"],
                "reasons": ["This opportunity has an existing immutable forecast."]}
    return _submit_swing(book, prediction, client, policy=policy, allow_extended=allow_extended)


def _submit_swing(book, prediction, client, *, policy=BROAD_POLICY, allow_extended=False):
    answer = {"ticker": prediction["symbol"], "strategy": "shares", "prediction_id": prediction["id"]}
    now, evidence = datetime.now(EASTERN), prediction["evidence"]
    try:
        window = market_window(now)
        approved = in_regular_session(now) or (allow_extended and window and window.name in {"pre_market", "after_hours"})
        if (prediction["model_version"] != policy or not approved
                or now >= datetime.fromisoformat(evidence["entry_deadline"])):
            raise ValueError("The original market entry window has closed.")
        if _earnings_overlap(client, prediction["symbol"], now, datetime.fromisoformat(prediction["exit_after"])):
            raise ValueError("An upcoming report invalidates the original market holding window.")
        result = enter(book, {"prediction_id": prediction["id"], "candidate": evidence["execution"]},
                       mcp_factory=lambda: nullcontext(client), idempotent=True, require_benchmark=True,
                       analysis={"technicals": evidence["technicals"]}, allow_extended=allow_extended)
    except (ValueError, KeyError, ArithmeticError) as exc:
        return {**answer, "status": "blocked", "reasons": [str(exc)]}
    fill, validation = result["fill"], result["validation"]
    return {**answer, "status": "filled" if fill else validation["status"], "fill_id": fill["id"] if fill else None,
            "reasons": validation["reasons"], "validation_details": validation.get("reason_details", []),
            "warnings": validation.get("warnings", [])}


def _record_execution(run, entry, source):
    status = entry["status"]
    label = {"filled": "accepted", "existing_fill": "accepted", "existing_prediction": "skipped",
             "market_data_unavailable": "unavailable", "blocked": "rejected"}.get(status, "skipped")
    limits = {"sizing_version": SIZING_VERSION, "symbol_concentration_warning_pct": CONCENTRATION_WARNING_PCT,
              "maximum_positions": 3, "quote_maximum_age_seconds": 120, "minimum_net_scenario_expected_pnl": 0}
    if details := entry.get("validation_details"):
        run.journal.record(run.job["id"], f"attempt:{run.job.get('attempt', 1)}:execution:{entry['ticker']}",
                           source=source, stage="execution", disposition=label, ticker=entry["ticker"],
                           policy=run.policy, model=MODEL, reasons=details, evidence={"execution": entry, "limits": limits})
    else:
        run.record("execution", entry["ticker"], source, label, entry.get("reason_code", status),
                   ticker=entry["ticker"], category="missing_data" if label == "unavailable" else "risk",
                   evidence=entry, threshold=limits, message=" ".join(entry.get("reasons") or [])[:1400] or None)


def run_market_paper(queue, job, directory, client, analyze, book, snapshot, state, reviewed, *, trigger=None):
    check = lambda: queue.check(job)
    journal = DecisionJournal(directory / "paper-decisions.sqlite3", check=check)
    now = datetime.now(EASTERN)
    extended_enabled = os.environ.get("PORTFOLIO_DESK_EXTENDED") == "1"
    window = market_window(now)
    off_hours = bool(trigger and extended_enabled and window and window.name != "regular")
    allow_extended = off_hours and window.name in {"pre_market", "after_hours"}
    policy = EXTENDED_POLICY if off_hours else INTRADAY_POLICY if trigger else BROAD_POLICY
    run = RunJournal(journal, job, policy=policy)
    trade_mode = job["workflow"] == "paper" or (job["workflow"] == "paper_event" and trigger is not None
                                               and os.environ.get("PORTFOLIO_DESK_INTRADAY_MODE") == "trade")
    enabled = trade_mode and (not off_hours or allow_extended)
    expiry = datetime.fromisoformat(job["lease_until"]) if job.get("lease_until") else now + timedelta(minutes=8)
    assess = assess_due(journal, client, forecast_only=trigger is not None)
    result = {"persisted": True, "benchmark_id": snapshot["id"], "benchmark_as_of": snapshot["benchmark_as_of"],
              "policy": policy, "entry_enabled": enabled, "market_session": window.name if window else None, **reviewed,
              "decision_outcomes_saved": len(assess["assessments"]), "outcome_requests_unavailable": assess["unavailable"],
              "outcome_backlog_deferred": assess["deferred_at_least"]}

    def finish(entry, symbols=(), **extra):
        return {**result, "decision": entry["status"], "entry": entry, "fill_id": entry.get("fill_id"),
                "candidates_screened": len(symbols), "candidate_tickers": list(symbols), **extra}

    pending = book.prediction_for_job(job["id"]) if enabled else None
    trigger_observed = datetime.fromisoformat(trigger["observed_at"]) if trigger else None
    trigger_deadline = min(trigger_observed + EVENT_MAX_AGE, window.end) if trigger and window else None
    if pending:
        previous = book.entry_for(pending["id"])
        if previous:
            entry = {"ticker": pending["symbol"], "status": "existing_fill", "fill_id": previous["id"], "prediction_id": pending["id"]}
        elif trigger_deadline and now >= trigger_deadline:
            entry = {"ticker": pending["symbol"], "status": "blocked", "reason_code": "intraday_signal_expired",
                     "prediction_id": pending["id"], "reasons": ["The original intraday signal is no longer timely."]}
        elif pending["strategy"] == "market swing shares":
            entry = _submit_swing(book, pending, client, policy=policy, allow_extended=allow_extended)
        else:
            entry = _submit_paper_prediction(book, pending, client, policy=pending["model_version"])
        _record_execution(run, entry, "recovery")
        return finish(entry)
    if not window or (not in_regular_session(now) and not off_hours):
        return finish({"status": "outside_session", "reasons": ["New paper positions require a regular session."]})
    if trigger:
        if now >= trigger_deadline or (extended_enabled and market_window(trigger_observed) != window):
            run.record("intraday_trigger", trigger["ticker"], "intraday_trigger", "skipped", "intraday_signal_expired",
                       ticker=trigger["ticker"], evidence=trigger, category="stale_information")
            if extended_enabled:
                queue.defer_signal(job, trigger, "intraday_signal_expired")
            return finish({"status": "expired", "reasons": ["The original intraday signal is no longer timely."]})
        run.record("intraday_trigger", trigger["ticker"], "intraday_trigger", "accepted", trigger["reason"],
                   ticker=trigger["ticker"], evidence=trigger)
        result["intraday_trigger"] = {key: trigger[key] for key in ("ticker", "reason", "observed_at")}

    research_path = directory / "research.sqlite3"
    prior = list_research(path=research_path)
    holdings, watchlist, news, calendar, events = _catalog(client, run, now, prior, _watchlist(directory),
                                                         ticker_filter=trigger["ticker"] if trigger else None)
    roster_path = directory / "sp500-roster.json"
    require_plain_path(roster_path)
    roster = load_roster(roster_path, now=now, refresh=True, check=check)
    deferred = queue.deferred_signals(now=now) if extended_enabled else []
    deadline = monotonic() + max(0, min(110, (expiry - datetime.now(EASTERN)).total_seconds() - 335))
    discovery = discover(client, roster, now=now, deadline=deadline,
                         holdings=holdings, watchlist=watchlist, news=news, earnings=calendar, trigger=trigger,
                         deferred=deferred)
    _screen_records(run, discovery)
    result.update(discovery_coverage=discovery["coverage"], roster=discovery["roster"], discovery_errors=discovery["errors"])
    rows = _finalists(run, client, discovery, events, now, extended=off_hours)
    if not rows:
        if trigger and extended_enabled and any(
                item["symbol"] == trigger["ticker"] and item["reason"] == "discovery_deadline"
                for item in discovery["records"]):
            queue.defer_signal(job, trigger, "discovery_deadline")
        return finish({"status": "pass", "reasons": ["No candidates cleared the research inputs."]})
    from .investment_evidence import enrich

    enrichment_budget = max(0, min(80, (expiry - datetime.now(EASTERN)).total_seconds() - 330))
    result["analysis"] = enrich(queue, job, directory, client, rows, book, run, now=now,
                                deadline=monotonic() + enrichment_budget, briefs=prior)
    if trigger_deadline:
        for row in rows.values():
            effective = min(trigger_deadline, datetime.fromisoformat(row["window"]["entry_deadline"]))
            row["window"] = {**row["window"], "entry_deadline": effective.isoformat()}
    benchmark = _capture_forecast_inputs(rows, client, extended=off_hours)
    ranking_inputs = _research_inputs(rows, news)
    from .bull_bear import VERSION as SHADOW_PROTOCOL
    from .forward_experiments import capture

    try:
        result["forward_experiment"] = capture(queue, job, directory, ranking_inputs,
                                                now=datetime.now(timezone.utc), check=check, benchmark=benchmark,
                                                existing_briefs=prior, protocol=SHADOW_PROTOCOL)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        # Comparison storage is optional. A failed archive must not veto a
        # production decision; lease failures remain fatal and propagate.
        result["forward_experiment"] = {"status": "archive_unavailable", "error_type": type(exc).__name__}
        run.record("experiment_capture", "archive", "research", "unavailable", "comparison_archive_unavailable",
                   category="missing_data", evidence=result["forward_experiment"])
    analysis_rows = {ticker: row for ticker, row in rows.items() if row.get("forecast_reference")}
    for ticker, row in rows.items():
        if ticker not in analysis_rows:
            run.record("analyst", ticker, _source(row), "unavailable", "forecast_reference_unavailable",
                       ticker=ticker, category="missing_data",
                       evidence={"model_called": False, "forecast_status": "quote_unavailable",
                                 "judgment_version": JUDGMENT_VERSION},
                       message="No fresh reference is available for a measurable assessment; model research was deferred.")
    if not analysis_rows:
        if trigger and extended_enabled:
            queue.defer_signal(job, trigger, "forecast_reference_unavailable")
        result["assessment_coverage"] = {"expected": len(rows), "recorded": len(rows), "forecasts": 0,
                                         "investment_passes": 0, "unavailable": len(rows), "contract_failures": 0}
        return finish({"status": "research_unavailable", "reasons": ["Fresh forecast references are unavailable."]}, rows)
    if (expiry - datetime.now(EASTERN)).total_seconds() < 305:
        for ticker, row in analysis_rows.items():
            run.record("analyst", ticker, _source(row), "skipped", "insufficient_job_time", ticker=ticker,
                       category="capacity", threshold={"seconds_remaining": 305})
        if trigger and extended_enabled:
            queue.defer_signal(job, trigger, "insufficient_job_time")
        return finish({"status": "pass", "reasons": ["Time remaining could not cover research and validation."]}, rows)
    context = research_context(now.date(), policy=BROAD_POLICY,
                               ranking_inputs=[row for row in ranking_inputs if row["ticker"] in analysis_rows],
                               intraday_trigger=trigger,
                               market_session=window.name,
                               market_reference={"ticker": "SPY", "quote_as_of": snapshot["benchmark_as_of"],
                                                 "technicals": discovery.get("market_technical")},
                               prior_forward_evidence=journal.learning_evidence())
    try:
        data = analyze("paper", list(analysis_rows), context)
    except (TimeoutExpired, WorkflowError, CodexMcpError):
        for ticker, row in analysis_rows.items():
            run.record("analyst", ticker, _source(row), "unavailable", "research_dependency_unavailable", ticker=ticker,
                       category="missing_data")
        raise

    def save(brief):
        check()
        return save_research(brief, path=research_path)

    saved, counts = audit_briefs(journal, job, data, analysis_rows, now.date(), policy=policy, kind=None, save=save,
                                calendar_dates={ticker: event["report"]["date"] for ticker, event in events.items()})
    occupied = {pos["instrument"]["symbol"] for pos in state["open_positions"]}
    entries = _choose(run, analysis_rows, data, saved, benchmark, occupied)
    analyst_records = [item for item in journal.for_job(job["id"], stage="analyst")
                       if item["case_key"].startswith(f"attempt:{job.get('attempt', 1)}:")]
    result["assessment_coverage"] = {
        "expected": len(rows), "recorded": len(analyst_records),
        "forecasts": sum(item.get("forecast") is not None for item in analyst_records),
        "investment_passes": sum(item["disposition"] == "rejected" and item["evidence"].get("strategy") == "pass"
                                 for item in analyst_records),
        "unavailable": sum(item["disposition"] == "unavailable" for item in analyst_records),
        "contract_failures": sum(any(reason["code"] in {"forecast_contract_incomplete", "trade_assessment_incomplete"}
                                     for reason in item["reasons"])
                                 for item in analyst_records),
    }
    result.update(brief_ids=list(dict.fromkeys(brief["id"] for _, brief in saved)), brief_validation_counts=counts)
    if extended_enabled and not off_hours:
        # Journal receipts represent the validated result. A ticker in raw model
        # output can still be unavailable (e.g. invalid forecast or stale anchor).
        reviewed_symbols = {item["ticker"] for item in analyst_records
                            if item["forecast"] and item["disposition"] in {"accepted", "rejected", "skipped"}
                            and any(event["source"] == "deferred_signal" for event in rows[item["ticker"]]["events"])}
        queue.resolve_deferred(job, sorted(reviewed_symbols), known_at=now)
    entry = {"status": "pass", "reasons": ["No candidate reached virtual execution."]}
    if analyst_records and all(item["disposition"] == "unavailable" for item in analyst_records):
        entry = {"status": "research_unavailable", "reasons": ["No candidate produced a complete, assessable research decision."]}
    if entries:
        for index, (ticker, choice, brief, row) in enumerate(entries):
            source = _source(row)
            if not enabled and off_hours and trade_mode:
                queue.defer_signal(job, trigger, "overnight_executable_depth_unverified")
                entry = {"ticker": ticker, "status": "market_data_unavailable",
                         "reason_code": "overnight_executable_depth_unverified",
                         "reasons": ["Overnight executable depth is unavailable. Research was deferred for a fresh review."]}
                _record_execution(run, entry, source)
                continue
            if index or not enabled:
                code = "per_run_entry_limit" if enabled else "diagnostics_only"
                run.record("execution", ticker, source, "skipped", code, ticker=ticker, category="capacity")
                continue
            if trigger_deadline and datetime.now(EASTERN) >= trigger_deadline:
                entry = {"ticker": ticker, "status": "blocked", "reason_code": "intraday_signal_expired",
                         "reasons": ["The original intraday signal expired during research."]}
                _record_execution(run, entry, source)
                continue
            try:
                if row["trade_kind"] == "earnings":
                    event = {**row, "metrics": row["earnings_analysis"]}
                    entry = _paper_entry(book, job["id"], choice, brief, event, client, policy=policy)
                else:
                    entry = _swing_entry(book, client, job["id"], choice, brief, row, policy=policy,
                                         allow_extended=allow_extended)
            except CodexMcpError as exc:
                _record_execution(run, {"ticker": ticker, "status": "market_data_unavailable",
                                        "reasons": [str(exc)]}, source)
                raise
            _record_execution(run, entry, source)
            if off_hours and entry["status"] == "market_data_unavailable":
                queue.defer_signal(job, trigger, "extended_execution_unavailable")
    return finish(entry, rows)
