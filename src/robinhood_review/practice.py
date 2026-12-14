"""Read market data and run forward paper practice with explicit assumptions."""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from time import sleep

from .codex_mcp import CodexMcp, CodexMcpError
from .market import (EASTERN, EXTENDED_MAX_SPREAD_PCT, EXTENDED_QUOTE_AGE, EXTENDED_SLIPPAGE_BPS,
                     ExtendedQuoteError, earnings_calendar, observed_quote, option_contract, stock_analysis)
from .market_sessions import in_regular_session, market_window, regular_close
from .paper import PaperBook
from .paper_sizing import CONCENTRATION_WARNING_PCT
from .quant import earnings_move_comparison, validate_candidate


def analyze(symbol):
    with CodexMcp() as client:
        return stock_analysis(client, symbol.strip().upper())


def discover(days):
    with CodexMcp() as client:
        return earnings_calendar(client, days)


def validate(payload):
    report = validate_candidate(payload)
    if isinstance(payload.get("historical_earnings"), dict):
        report["earnings_move_comparison"] = earnings_move_comparison(payload["historical_earnings"], report)
    return report


def midpoint(quote):
    bid, ask = Decimal(quote["bid"]), Decimal(quote["ask"])
    if not 0 < bid <= ask:
        raise ValueError("The quote does not have a positive two-sided market.")
    return str((bid + ask) / 2)


def quote_time(quote):
    return datetime.fromisoformat(quote["as_of"].replace("Z", "+00:00"))


def fresh_quote(client, instrument, *, depth=False, allow_extended=False):
    kwargs = {"allow_extended": True} if allow_extended else {}
    return require_fresh_quote(observed_quote(client, instrument, depth=depth, **kwargs))


def require_fresh_quote(quote):
    at = quote_time(quote)
    ahead = (at - datetime.now(timezone.utc)).total_seconds()
    if 0 < ahead <= 2:
        # Wait for small provider clock skew without altering the observed timestamp.
        sleep(ahead)
    age = datetime.now(timezone.utc) - at
    if age < timedelta(0):
        raise ValueError("Quote is dated in the future.")
    if age > timedelta(seconds=120):
        raise ValueError("Quote is stale.")
    return quote


def benchmark_quote(client, *, allow_extended=False):
    kwargs = {"allow_extended": True} if allow_extended else {}
    quote = fresh_quote(client, {"kind": "stock", "symbol": "SPY"}, **kwargs)
    result = {"symbol": "SPY", "as_of": quote["as_of"], "price": midpoint(quote), "source": quote["source"]}
    if proof := quote.get("extended_market"):
        result["extended_market"] = {key: proof[key] for key in ("session", "trading_day")}
    return result


def _reason(exc):
    return {"reason": str(exc), **({"reason_details": [exc.detail]} if isinstance(exc, ExtendedQuoteError) else {})}


def _entry_unavailable(exc):
    reason = _reason(exc)
    return {"validation": {"can_paper_trade": False, "status": "market_data_unavailable",
                           "reasons": [reason.pop("reason")], **reason}, "fill": None}


def _matched_benchmark(quote, benchmark):
    proof = quote.get("extended_market")
    observed = benchmark.get("extended_market")
    if proof and (not observed or any(proof[key] != observed[key] for key in ("session", "trading_day"))
                  or abs(quote_time(quote) - quote_time(benchmark)) > EXTENDED_QUOTE_AGE):
        return None
    if not proof and observed:
        return None
    return benchmark["price"]


def enter(book, payload, *, mcp_factory=CodexMcp, idempotent=False, analysis=None,
          require_benchmark=False, require_sellout=False, allow_extended=False):
    """Validate with an observed quote before opening a virtual position."""
    prediction_id = payload["prediction_id"]
    if idempotent and (prior := book.entry_for(prediction_id)):
        return {"validation": prior.get("validation"), "fill": prior}
    state = book.summary()
    if len(state["open_positions"]) >= 3:
        raise ValueError("The practice workflow allows up to three simultaneous positions.")
    prediction = book.get_prediction(prediction_id)
    if prediction["strategy"].lower() == "pass":
        raise ValueError("A recorded pass cannot become a paper trade.")
    candidate = dict(payload["candidate"])
    if not prediction.get("exit_after") or not prediction.get("max_loss_usd"):
        raise ValueError("Record an objective time exit and maximum loss in the original prediction first.")
    candidate["exit_at"] = prediction["exit_after"]
    candidate["max_loss"] = min(Decimal(prediction["max_loss_usd"]), Decimal(str(candidate["max_loss"])))
    # A previously recorded order can retain a tighter hard concentration mandate.
    recorded_limits = prediction["evidence"].get("execution", {})
    if (original_limit := recorded_limits.get("max_concentration_pct")) is not None:
        requested = candidate.get("max_concentration_pct", original_limit)
        candidate["max_concentration_pct"] = min(Decimal(str(original_limit)), Decimal(str(requested)))
    candidate["concentration_warning_pct"] = CONCENTRATION_WARNING_PCT
    instrument = prediction["instrument"]
    strategy = "shares" if instrument["kind"] == "stock" else instrument["option_type"]
    flags = {"allow_extended": True} if allow_extended else {}
    if allow_extended and instrument["kind"] == "option" and not in_regular_session(datetime.now(timezone.utc)):
        return _entry_unavailable(ExtendedQuoteError("extended_instrument", "timing",
                                                     "Options require the regular U.S. session for paper execution."))
    with mcp_factory() as client:
        if instrument["kind"] == "option":
            actual = option_contract(client, instrument["contract_id"])
            if any(actual[k] != instrument[k] for k in ("symbol", "option_type", "expiration")) or Decimal(actual["strike"]) != Decimal(instrument["strike"]):
                raise ValueError("Recorded option terms do not match the official contract.")
        try:
            quote = fresh_quote(client, instrument, depth=True, **flags)
            underlying = quote if strategy == "shares" else fresh_quote(client, {"kind": "stock", "symbol": prediction["symbol"]})
        except ValueError as exc:
            return _entry_unavailable(exc)
        if quote.get("extended_market"):
            quantity = Decimal(str(candidate["quantity"]))
            if quantity.is_finite() and quantity != quantity.to_integral_value():
                return _entry_unavailable(ExtendedQuoteError("extended_fractional_quantity", "risk",
                    "Extended-hours paper fills require whole shares.", observed={"quantity": str(quantity)}))
            candidate["slippage_bps"] = EXTENDED_SLIPPAGE_BPS
            candidate["max_spread_pct"] = min(EXTENDED_MAX_SPREAD_PCT, Decimal(str(candidate.get("max_spread_pct", EXTENDED_MAX_SPREAD_PCT))))
            candidate["quote_max_age_seconds"] = min(30, Decimal(str(candidate.get("quote_max_age_seconds", 30))))
        try:
            benchmark = benchmark_quote(client, **flags)
            if price := _matched_benchmark(quote, benchmark):
                quote["benchmark_price"] = price
            elif require_benchmark:
                return _entry_unavailable(ExtendedQuoteError("extended_benchmark_unmatched", "liquidity",
                                                             "The SPY quote does not match the stock quote's market session and time."))
        except (ValueError, CodexMcpError) as exc:
            if require_benchmark:
                return {"validation": {"can_paper_trade": False, "status": "market_data_unavailable",
                                       "reasons": [f"Matched SPY quote unavailable: {exc}"]}, "fill": None}
        if analysis is None:
            analysis = stock_analysis(client, prediction["symbol"])
        candidate["technical"] = analysis["technicals"]
    if guard := candidate.get("forecast_entry_guard"):
        anchor, move, limit = (Decimal(str(guard[k])) for k in ("reference", "expected_move_pct", "maximum_drift_pct"))
        spot = Decimal(midpoint(underlying))
        drift = (spot / anchor - 1) * 100
        target = anchor * (1 + move / 100)
        if abs(drift) > limit or (guard["direction"] == "up" and spot >= target) or (guard["direction"] == "down" and spot <= target):
            message = "Live underlying moved too far from the recorded forecast or already reached its target."
            return {"validation": {"can_paper_trade": False, "status": "blocked", "reasons": [message],
                                   "reason_details": [{"code": "forecast_price_drift", "category": "risk", "message": message,
                                                       "observed": {"drift_pct": str(drift), "spot": str(spot)},
                                                       "threshold": {"maximum_drift_pct": str(limit), "target": str(target)}}]},
                    "fill": None}
    now = datetime.now(timezone.utc)
    candidate.update(strategy=strategy, as_of=now.isoformat(), symbol=prediction["symbol"],
                     cash_available=state["buying_power"], portfolio_value=state["equity"],
                     existing_symbol_exposure=str(sum((Decimal(str(row.get("market_value") or row.get("entry_cost") or 0))
                         for row in state["open_positions"] if row["instrument"]["symbol"] == prediction["symbol"]), Decimal(0))),
                     spot={"price": midpoint(underlying),
                           "timestamp": underlying["as_of"]})
    pricing = {**quote, "timestamp": quote["as_of"]}
    if strategy == "shares":
        candidate["equity_quote"] = pricing
    else:
        expiration_day = datetime.fromisoformat(instrument["expiration"]).date()
        expiration_close = regular_close(expiration_day)
        if expiration_close is None or ((require_sellout or prediction.get("scheduled_job_id")) and not actual.get("sellout_at")):
            raise ValueError("The option needs a verified expiration session and sellout time.")
        expiration = datetime.combine(expiration_day, expiration_close, EASTERN)
        if actual.get("sellout_at") and datetime.fromisoformat(prediction["exit_after"]) >= datetime.fromisoformat(actual["sellout_at"].replace("Z", "+00:00")):
            raise ValueError("Plan to exit before the contract's official sellout time.")
        candidate["legs"] = [{**pricing, "kind": strategy, "strike": instrument["strike"],
                              "multiplier": instrument["multiplier"], "expires_at": expiration.isoformat(),
                              "implied_volatility": quote.get("implied_volatility")}]
    report = validate_candidate(candidate)
    if evidence := prediction.get("evidence", {}).get("portfolio_risk"):
        from .portfolio_risk import validate_context

        report["portfolio_risk"] = validate_context(evidence, state["open_positions"], state["equity"],
                                                    report.get("entry_cost", evidence["exposure"]["hypothetical_debit"]))
    if prediction.get("evidence", {}).get("analysis_version"):
        report["analysis_version"] = prediction["evidence"]["analysis_version"]
    if not report.get("can_paper_trade"):
        return {"validation": report, "fill": None}
    fee = Decimal(str(candidate["fee_per_unit"])) * Decimal(str(candidate["quantity"]))
    try:
        return {"validation": report, "fill": book.open(prediction_id, quote, candidate["quantity"],
                                                         fee=str(fee), slippage_bps=candidate["slippage_bps"],
                                                         validation=report, practice_limits=True, **flags)}
    except ExtendedQuoteError as exc:
        return _entry_unavailable(exc)


def monitor(book, *, mcp_factory=CodexMcp, snapshot_key=None, require_benchmark=False, positions_only=False,
            allow_extended=False, execute_extended=True):
    """Check predefined time exits and mark positions with current observed quotes."""
    summary = book.summary()
    positions = summary.get("open_positions") or []
    report = {"marked": [], "closed": [], "observed": [], "unavailable": []}
    if positions_only and not positions:
        return report
    now = datetime.now(timezone.utc)
    flags = {"allow_extended": True} if allow_extended else {}
    with mcp_factory() as client:
        benchmark = None
        if allow_extended or in_regular_session(now):
            try:
                benchmark = benchmark_quote(client, **flags)
            except (ValueError, CodexMcpError):
                if require_benchmark and in_regular_session(now):
                    raise
        for position in positions:
            position_id = position["id"]
            try:
                instrument = position["instrument"]
                if instrument["kind"] == "option" and now.astimezone(EASTERN).date().isoformat() >= instrument["expiration"]:
                    closes = client.call("get_equity_quotes", {"symbols": [instrument["symbol"]]}).get("results") or []
                    close = next((r.get("close") for r in closes if r.get("close") and not r["close"].get("interpolated")
                                  and r["close"].get("date") == instrument["expiration"]), None)
                    if close:
                        expiration = datetime.fromisoformat(instrument["expiration"]).date()
                        closing = regular_close(expiration)
                        observed = datetime.combine(expiration, closing, EASTERN) if closing else None
                        if observed and now >= observed:
                            book.settle(position_id, {"observed_at": observed.isoformat(), "underlying_price": close["price"],
                                                       "source": "Robinhood official underlying close; modeled intrinsic cash equivalent"})
                            report["closed"].append(position_id)
                            continue
                    if now.astimezone(EASTERN).date() > datetime.fromisoformat(instrument["expiration"]).date():
                        raise ValueError("Expired option awaits its exact official expiration-session underlying close.")
                current = datetime.now(timezone.utc)
                regular = in_regular_session(current)
                if not regular and not allow_extended:
                    raise ExtendedQuoteError("off_hours_observation_disabled", "timing",
                                             "Outside the regular session, marks require verified extended-hours quotes.")
                depth = regular or execute_extended
                try:
                    quote = fresh_quote(client, instrument, depth=depth, **flags)
                except (ExtendedQuoteError, CodexMcpError) as exc:
                    current = datetime.now(timezone.utc)
                    if not (depth and allow_extended and instrument["kind"] == "stock" and market_window(current)
                            and not in_regular_session(current)):
                        raise
                    report["unavailable"].append({"id": position_id, **_reason(exc)})
                    quote = fresh_quote(client, instrument, allow_extended=True)
                    book.mark(position_id, quote, allow_extended=True)
                    report["marked"].append(position_id)
                    continue
                if benchmark and (price := _matched_benchmark(quote, benchmark)):
                    quote["benchmark_price"] = price
                execution = position["entry_execution"]
                proof = quote.get("extended_market")
                if not proof and not in_regular_session(datetime.now(timezone.utc)):
                    raise ExtendedQuoteError("extended_quote_provenance", "liquidity",
                                             "The quote lacks proof for the current extended-hours session.")
                can_execute = depth and (execute_extended or not proof)
                reason = book.exit_reason(position_id, quote, **flags) if can_execute else None
                if reason:
                    try:
                        book.close(position_id, quote, fee=execution["fee"],
                                   slippage_bps=execution["slippage_bps"], reason=reason, **flags)
                    except ExtendedQuoteError as exc:
                        if exc.detail["code"] != "extended_insufficient_depth":
                            raise
                        report["unavailable"].append({"id": position_id, **_reason(exc)})
                    else:
                        report["closed"].append(position_id)
                        continue
                book.mark(position_id, quote, **flags)
                report["marked"].append(position_id)
            except (ValueError, CodexMcpError) as exc:
                report["unavailable"].append({"id": position_id, **_reason(exc)})
        if positions_only:
            return report
        for prediction in summary.get("predictions", []):
            if not allow_extended and not in_regular_session(now):
                break
            if not prediction.get("reference_price") or prediction.get("observations"):
                continue
            due = (datetime.fromisoformat(prediction["exit_after"]) if prediction.get("exit_after") else
                   datetime.fromisoformat(prediction["created_at"]) + timedelta(days=prediction["horizon_days"]))
            if now < due:
                continue
            try:
                quote = fresh_quote(client, {"kind": "stock", "symbol": prediction["symbol"]}, **flags)
                observed_at = quote_time(quote)
                actual_now = datetime.now(timezone.utc)
                if not due <= observed_at <= actual_now or actual_now - observed_at > timedelta(seconds=120):
                    continue
                book.observe(prediction["id"], {"observed_at": quote["as_of"], "underlying_price": midpoint(quote),
                                               "source": quote["source"], "notes": "First observed market midpoint after the horizon; scheduling can delay measurement."}, first_only=True)
                report["observed"].append(prediction["id"])
            except (ValueError, CodexMcpError) as exc:
                report["unavailable"].append({"prediction_id": prediction["id"], "reason": str(exc)})
        if benchmark and book.summary()["equity"] is not None:
            # Refresh the benchmark after any position/outcome requests for this run.
            if require_benchmark and datetime.now(timezone.utc) - quote_time(benchmark) > timedelta(seconds=90):
                benchmark = benchmark_quote(client, **flags)
            report["snapshot"] = book.snapshot(benchmark, key=snapshot_key)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    analysis = sub.add_parser("analyze")
    analysis.add_argument("symbol")
    calendar = sub.add_parser("earnings")
    calendar.add_argument("--days", type=int, choices=range(1, 32), default=7, metavar="1..31")
    sub.add_parser("validate", help="Evaluate a candidate JSON object from stdin.")
    sub.add_parser("monitor", help="Mark open paper positions and evaluate their recorded exits.")
    sub.add_parser("enter", help="Validate and open a paper-only position from JSON stdin.")
    args = parser.parse_args(argv)
    try:
        if args.command == "analyze":
            result = analyze(args.symbol)
        elif args.command == "earnings":
            result = discover(args.days)
        elif args.command == "validate":
            result = validate(json.load(sys.stdin))
        else:
            book = PaperBook(args.db) if args.db else PaperBook()
            result = enter(book, json.load(sys.stdin)) if args.command == "enter" else monitor(book)
    except (ValueError, KeyError, TypeError, ArithmeticError, CodexMcpError, OSError) as exc:
        parser.exit(1, f"Paper research: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
