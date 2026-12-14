"""Offline, paired research comparisons with common opportunities and execution.

This module never fetches data, invokes a model, writes a ledger, or promotes a
policy. Historical daily-open fills are a research approximation, not executable
quotes or a replay of the production intraday stop/target system.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from math import floor, isfinite, sqrt
from random import Random
from statistics import mean, stdev
import sys

from .evaluation import _instant, _metrics, chronological_split
from .market_sessions import EASTERN, regular_close


VERSION = "paired-research-evaluation-v1"
ARMS = ("baseline", "enhanced")


def _number(value, name, *, positive=False):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number.")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f"{name} must be a finite number.") from None
    if not isfinite(number) or positive and number <= 0:
        raise ValueError(f"{name} must be {'positive and ' if positive else ''}finite.")
    return number


def _optional(value, name):
    return None if value is None else _number(value, name)


def _arm(raw):
    raw = raw or {"status": "unavailable"}
    if raw.get("status") not in {"evaluated", "unavailable"}:
        raise ValueError("Arm status must be evaluated or unavailable.")
    if raw["status"] == "evaluated" and raw.get("action") not in {"buy", "pass"}:
        raise ValueError("An evaluated arm must declare buy or pass.")
    direction = raw.get("direction")
    if direction not in {None, "up", "down", "flat"}:
        raise ValueError("Direction must be up, down, flat, or unknown.")
    expected = _optional(raw.get("expected_return_pct"), "expected_return_pct")
    confidence = _optional(raw.get("confidence"), "confidence")
    if expected is not None and expected < -100 or confidence is not None and not 0 <= confidence <= 1:
        raise ValueError("Forecast return or probability is outside its supported range.")
    return {**raw, "direction": direction, "expected_return_pct": expected, "confidence": confidence}


def _prepare(opportunities, cutoff):
    seen, rows = set(), []
    for raw in opportunities:
        identity = str(raw.get("id", ""))
        ticker = raw.get("ticker")
        if not identity or identity in seen or not isinstance(ticker, str) or not ticker:
            raise ValueError("Every opportunity needs a unique id and a ticker.")
        seen.add(identity)
        predicted = _instant(raw.get("prediction_at"), "prediction_at")
        features = _instant(raw.get("features_as_of"), "features_as_of")
        if not features <= predicted <= cutoff:
            raise ValueError("Require features_as_of <= prediction_at <= as_of.")
        reference = _number(raw.get("reference_price"), "reference_price", positive=True)
        horizon = raw.get("horizon_sessions", 3)
        if type(horizon) is not int or horizon not in {3, 5, 10}:
            raise ValueError("Research horizons must be 3, 5, or 10 sessions.")
        arms = {name: _arm((raw.get("arms") or {}).get(name)) for name in ARMS}
        row = {**raw, "id": identity, "reference_price": reference, "arms": arms,
               "features_as_of": features.isoformat(), "prediction_at": predicted.isoformat(),
               "horizon_sessions": horizon, "known": False}
        outcome = raw.get("outcome")
        if outcome and outcome.get("label_available_at"):
            label = _instant(outcome["label_available_at"], "label_available_at")
            # Future outcome values are not read until their label is available.
            if label <= cutoff:
                entry = _instant(outcome.get("entry_at"), "entry_at")
                exit_at = _instant(outcome.get("exit_at"), "exit_at")
                if not predicted < entry < exit_at <= label:
                    raise ValueError("Require prediction_at < entry_at < exit_at <= label_available_at.")
                row.update(known=True, outcome={**outcome, "entry_at": entry.isoformat(),
                           "exit_at": exit_at.isoformat(), "label_available_at": label.isoformat(),
                           "entry_open": _number(outcome.get("entry_open"), "entry_open", positive=True),
                           "exit_open": _number(outcome.get("exit_open"), "exit_open", positive=True)})
                row["outcome_at"] = exit_at.isoformat()
                row["label_available_at"] = label.isoformat()
        rows.append(row)
    return sorted(rows, key=lambda row: (row["prediction_at"], row.get("priority", 0), row["ticker"], row["id"]))


def _prediction_rows(rows, arm):
    result = []
    for row in rows:
        decision = row["arms"][arm]
        if decision["status"] != "evaluated":
            continue
        actual = (row["outcome"]["exit_open"] / row["reference_price"] - 1) * 100
        direction = "up" if actual > .25 else "down" if actual < -.25 else "flat"
        result.append({"id": row["id"], "direction_correct": direction == decision["direction"]
                       if decision["direction"] is not None else None,
                       "confidence": decision["confidence"], "underlying_return_pct": actual,
                       "expected_underlying_return_pct": decision["expected_return_pct"],
                       "action": decision.get("action")})
    return result


def _is_close(at):
    local = at.astimezone(EASTERN)
    close = regular_close(local.date())
    return close is not None and local.time().replace(tzinfo=None) == close


def _consecutive(days):
    if not days:
        return False
    observed = set(days)
    day = days[0]
    while day <= days[-1]:
        if not 2026 <= day.year <= 2028:
            return False
        if regular_close(day) and day not in observed:
            return False
        day += timedelta(days=1)
    return True


def _risk(curve):
    high, drawdown = None, 0.0
    observed = [point for point in curve if point["fresh"]]
    for point in observed:
        high = max(high or point["equity"], point["equity"])
        drawdown = max(drawdown, (1 - point["equity"] / high) * 100)
    daily = {point["at"].astimezone(EASTERN).date(): point for point in curve if point["daily_close"]}
    days = sorted(daily)
    returns = [(daily[right]["equity"] / daily[left]["equity"] - 1) * 100
               for left, right in zip(days, days[1:])]
    complete = _consecutive(days) and all(point["fresh"] for point in daily.values())
    volatility = stdev(returns) if len(returns) >= 2 and complete else None
    return {"sampled_max_drawdown_pct": drawdown if observed else None,
            "valuation_observations": len(curve), "fresh_valuation_observations": len(observed),
            "stale_valuation_observations_excluded": len(curve) - len(observed),
            "daily_close_samples": len(daily), "daily_return_samples": len(returns),
            "stale_daily_close_samples": sum(not point["fresh"] for point in daily.values()),
            "daily_panel_complete": complete, "daily_volatility_pct": volatility,
            "annualized_volatility_pct": volatility * sqrt(252) if volatility is not None else None,
            "annualized_sharpe_zero_cash_rate": mean(returns) / volatility * sqrt(252)
            if volatility is not None and volatility > 0 and len(returns) >= 20 else None,
            "risk_basis": "Saved observation grid; annualized metrics require consecutive verified exchange-session closes."}


def _panel(rows, cutoff):
    quotes, entries, exits, closes = defaultdict(dict), defaultdict(list), defaultdict(list), set()

    def price(at, ticker, value):
        value = _number(value, "market price", positive=True)
        prior = quotes[at].get(ticker)
        if prior is not None and abs(prior - value) > 1e-8 * max(1, value):
            raise ValueError("Conflicting prices in the common market panel.")
        quotes[at][ticker] = value

    for row in rows:
        predicted = _instant(row["prediction_at"], "prediction_at")
        price(predicted, row["ticker"], row["reference_price"])
        if row.get("benchmark_reference_price") is not None:
            price(predicted, "SPY", row["benchmark_reference_price"])
        outcome = row["outcome"]
        entry, exit_at = (_instant(outcome[key], key) for key in ("entry_at", "exit_at"))
        entries[entry].append(row)
        exits[exit_at].append(row)
        price(entry, row["ticker"], outcome["entry_open"])
        price(exit_at, row["ticker"], outcome["exit_open"])
        for key, at in (("benchmark_entry_open", entry), ("benchmark_exit_open", exit_at)):
            if outcome.get(key) is not None:
                price(at, "SPY", outcome[key])
        for mark in outcome.get("daily_marks", []):
            at = _instant(mark["at"], "daily mark")
            if at > cutoff:
                continue
            price(at, row["ticker"], mark["close"])
            if mark.get("benchmark_close") is not None:
                price(at, "SPY", mark["benchmark_close"])
            if _is_close(at):
                closes.add(at)
    if not rows:
        return quotes, entries, exits, closes
    start = min(_instant(row["prediction_at"], "prediction_at") for row in rows)
    end = max(_instant(row["outcome"]["exit_at"], "exit_at") for row in rows)
    # Flat cash has an exact known daily value even between opportunity windows.
    # A held stock still needs its own contemporaneous close; otherwise the
    # portfolio point is explicitly stale and cannot establish daily risk.
    day = start.astimezone(EASTERN).date()
    while day <= end.astimezone(EASTERN).date():
        if (close := regular_close(day)) is not None:
            at = datetime.combine(day, close, EASTERN).astimezone(timezone.utc)
            if start <= at <= end:
                quotes.setdefault(at, {})
                closes.add(at)
        day += timedelta(days=1)
    quotes = {at: values for at, values in quotes.items() if start <= at <= end}
    return quotes, entries, exits, closes


def _simulate(rows, arm, *, cutoff, settings, shared):
    cash, positions = settings["initial_cash"], {}
    quotes, entries, exits, closes = shared
    prices, fresh_at, curve, trades, blocked = {}, {}, [], [], []
    attempts, attempted_batches, trade_pnl = 0, set(), {}
    peak_exposure = 0.0
    friction_buy = (1 + settings["half_spread_bps"] / 10000) * (1 + settings["slippage_bps"] / 10000)
    friction_sell = (1 - settings["half_spread_bps"] / 10000) * (1 - settings["slippage_bps"] / 10000)

    def equity():
        return cash + sum(position["quantity"] * prices[position["ticker"]] for position in positions.values())

    def block(row, code):
        blocked.append({"id": row["id"], "code": code})

    for at in sorted(quotes):
        prices.update(quotes[at])
        fresh_at.update({symbol: at for symbol in quotes[at]})
        for row in exits.get(at, []):
            position = positions.pop(row["id"], None)
            if position is None:
                continue
            exit_price = row["outcome"]["exit_open"] * friction_sell
            proceeds = position["quantity"] * exit_price - settings["fee_per_side"]
            cash += proceeds
            pnl = proceeds - position["debit"]
            gross_pnl = position["quantity"] * (row["outcome"]["exit_open"] - row["outcome"]["entry_open"])
            trade_pnl[row["id"]] = pnl
            spy_entry, spy_exit = (row["outcome"].get(key) for key in ("benchmark_entry_open", "benchmark_exit_open"))
            spy_pnl = None
            if spy_entry is not None and spy_exit is not None:
                spy_entry = _number(spy_entry, "benchmark_entry_open", positive=True)
                spy_exit = _number(spy_exit, "benchmark_exit_open", positive=True)
                units = (position["debit"] - settings["fee_per_side"]) / (spy_entry * friction_buy)
                spy_pnl = units * spy_exit * friction_sell - settings["fee_per_side"] - position["debit"]
            trades.append({"id": row["id"], "ticker": row["ticker"], "quantity": position["quantity"],
                           "entry_at": position["entry_at"], "exit_at": at.isoformat(),
                           "entry_price": position["entry_price"], "exit_price": exit_price,
                           "debit": position["debit"], "net_pnl": pnl, "modeled_execution_cost_usd": gross_pnl - pnl,
                           "net_return_pct": pnl / position["debit"] * 100,
                           "matched_notional_spy_net_pnl": spy_pnl,
                           "matched_notional_spy_net_return_pct": spy_pnl / position["debit"] * 100 if spy_pnl is not None else None,
                           "net_active_return_vs_matched_spy_pp": (pnl - spy_pnl) / position["debit"] * 100
                           if spy_pnl is not None else None})
        for row in sorted(entries.get(at, []), key=lambda item: (item.get("priority", 0), item["ticker"], item["id"])):
            decision = row["arms"][arm] if arm in ARMS else {"status": "evaluated", "action": "buy" if arm == "always_buy" else "pass"}
            if decision["status"] != "evaluated" or decision.get("action") != "buy":
                continue
            if any(position["ticker"] == row["ticker"] for position in positions.values()):
                block(row, "existing_symbol_position")
                continue
            batch = row.get("batch_id") or row["prediction_at"]
            if batch in attempted_batches:
                block(row, "per_batch_attempt_limit")
                continue
            attempted_batches.add(batch)
            attempts += 1
            if len(positions) >= settings["max_positions"]:
                block(row, "maximum_positions")
                continue
            raw_open, reference = row["outcome"]["entry_open"], row["reference_price"]
            if abs((raw_open / reference - 1) * 100) > 1 + 1e-10:
                block(row, "forecast_price_drift")
                continue
            if arm in ARMS:
                expected = decision["expected_return_pct"]
                if decision["direction"] is None or expected is None:
                    block(row, "actionable_forecast_unavailable")
                    continue
                if decision["direction"] != "up" or expected <= .25:
                    block(row, "forecast_direction_inconsistent")
                    continue
                if raw_open >= reference * (1 + expected / 100):
                    block(row, "forecast_target_already_reached")
                    continue
            entry_price = row["outcome"]["entry_open"] * friction_buy
            budget = (cash * settings["allocation_cash_pct"] / 100 if "allocation_cash_pct" in settings else
                      min(settings["max_debit"], cash, equity() * settings["max_symbol_pct"] / 100))
            quantity = floor(max(0, budget - settings["fee_per_side"]) / entry_price)
            if quantity < 1:
                block(row, "insufficient_capital_for_one_share")
                continue
            debit = quantity * entry_price + settings["fee_per_side"]
            if debit > budget + 1e-8:
                raise AssertionError("The historical simulator exceeded its shared capital constraint.")
            cash -= debit
            positions[row["id"]] = {"ticker": row["ticker"], "quantity": quantity, "debit": debit,
                                    "entry_at": at.isoformat(), "entry_price": entry_price}
        total = equity()
        exposure = sum(position["quantity"] * prices[position["ticker"]] for position in positions.values())
        peak_exposure = max(peak_exposure, exposure / total * 100 if total > 0 else 0)
        curve.append({"at": at, "equity": total, "daily_close": at in closes,
                      "fresh": all(fresh_at[position["ticker"]] == at for position in positions.values())})
    if positions:
        raise AssertionError("A completed comparison left an unresolved simulated position.")
    wins = [trade["net_pnl"] for trade in trades if trade["net_pnl"] > 0]
    losses = [trade["net_pnl"] for trade in trades if trade["net_pnl"] < 0]
    final = curve[-1]["equity"] if curve else settings["initial_cash"]
    matched = [trade["matched_notional_spy_net_pnl"] for trade in trades
               if trade["matched_notional_spy_net_pnl"] is not None]
    matched_pnl = sum(matched) if len(matched) == len(trades) else None
    return {"initial_cash": settings["initial_cash"], "ending_equity": final,
            "net_pnl": final - settings["initial_cash"],
            "net_return_pct": (final / settings["initial_cash"] - 1) * 100,
            "modeled_execution_cost_usd": sum(trade["modeled_execution_cost_usd"] for trade in trades),
            "entry_attempts": attempts, "completed_trade_count": len(trades), "win_count": len(wins),
            "loss_count": len(losses), "win_fraction": len(wins) / len(trades) if trades else None,
            "average_gain_usd": mean(wins) if wins else None, "average_loss_usd": mean(losses) if losses else None,
            "blocked_counts": dict(Counter(item["code"] for item in blocked)),
            "matched_notional_spy": {
                "matched_trade_count": len(matched), "total_trade_count": len(trades),
                "net_pnl": matched_pnl,
                "net_return_on_initial_cash_pct": matched_pnl / settings["initial_cash"] * 100 if matched_pnl is not None else None,
                "active_pnl_usd": final - settings["initial_cash"] - matched_pnl if matched_pnl is not None else None,
                "basis": "Analytical fractional SPY notional on each executed stock entry/exit, with the same debit and costs; not a separate executable book."},
            "maximum_observed_invested_pct": peak_exposure, "risk": _risk(curve),
            "trades": trades, "blocked": blocked,
            "equity_curve": [{**point, "at": point["at"].isoformat()} for point in curve]}, trade_pnl


def _benchmark(shared, settings):
    quotes, entries, exits, _ = shared
    if not entries:
        return {"price_return_pct": None, "net_return_pct": None, "cash_return_pct": 0.0,
                "source": "SPY price benchmark; no dividends or cash interest"}
    first, last = min(entries), max(exits)
    start, end = quotes.get(first, {}).get("SPY"), quotes.get(last, {}).get("SPY")
    raw = (end / start - 1) * 100 if start and end else None
    buy = (1 + settings["half_spread_bps"] / 10000) * (1 + settings["slippage_bps"] / 10000)
    sell = (1 - settings["half_spread_bps"] / 10000) * (1 - settings["slippage_bps"] / 10000)
    net = ((end * sell / (start * buy) - 1) * 100 - settings["fee_per_side"] * 2 / settings["initial_cash"] * 100
           if start and end else None)
    return {"start_at": first.isoformat(), "end_at": last.isoformat(), "price_return_pct": raw,
            "net_return_pct": net, "cash_return_pct": 0.0,
            "source": "100% capital SPY price benchmark; no dividends or cash interest",
            "risk_budget_note": ("SPY full investment differs from the hypothetical 10%-of-available-cash/three-position budget."
                                 if "allocation_cash_pct" in settings else
                                 "SPY full investment differs from the experimental 500-dollar/three-position budget.")}


def _interval(values, *, draws):
    grouped = defaultdict(list)
    for day, value in values:
        grouped[day].append(value)
    if len(grouped) < 3 or not values:
        return {"sample_size": len(values), "decision_day_clusters": len(grouped),
                "mean_difference": mean(value for _, value in values) if values else None,
                "interval_95": None}
    generator, days = Random(0), sorted(grouped)
    simulated = []
    for _ in range(draws):
        sample = [value for _ in days for value in grouped[generator.choice(days)]]
        simulated.append(mean(sample))
    simulated.sort()
    return {"sample_size": len(values), "decision_day_clusters": len(days),
            "mean_difference": mean(value for _, value in values),
            "interval_95": [simulated[int(.025 * (draws - 1))], simulated[int(.975 * (draws - 1))]],
            "method": "Seeded paired bootstrap by Eastern decision day; descriptive, not an independence guarantee."}


def _cohort(rows, *, cutoff, settings, draws):
    paired = [row for row in rows if all(row["arms"][name]["status"] == "evaluated" for name in ARMS)]
    shared, paired_shared = _panel(rows, cutoff), _panel(paired, cutoff)
    simulations, pnls = {}, {}
    for scope, selected, panel in (("paired_complete_analysis", paired, paired_shared), ("operational_with_missing_analysis_cash", rows, shared)):
        books = {}
        for arm in (*ARMS, "always_buy", "cash"):
            books[arm], pnl = _simulate(selected, arm, cutoff=cutoff, settings=settings, shared=panel)
            if scope == "paired_complete_analysis" and arm in ARMS:
                pnls[arm] = pnl
        benchmark = _benchmark(panel, settings)
        for book in books.values():
            book["active_return_vs_spy_price_pp"] = (book["net_return_pct"] - benchmark["price_return_pct"]
                                                     if benchmark["price_return_pct"] is not None else None)
            book["active_return_vs_spy_net_pp"] = (book["net_return_pct"] - benchmark["net_return_pct"]
                                                   if benchmark["net_return_pct"] is not None else None)
        simulations[scope] = {"opportunities": len(selected), "books": books, "benchmark": benchmark}
    predictions = {arm: _metrics(_prediction_rows(paired, arm)) for arm in ARMS}
    scores = {arm: {row["id"]: row for row in _prediction_rows(paired, arm)} for arm in ARMS}
    matched_ids = {row["id"] for row in paired if all(
        row["arms"][arm]["direction"] is not None and row["arms"][arm]["expected_return_pct"] is not None for arm in ARMS)}
    calibrated_ids = {identity for identity in matched_ids if all(scores[arm][identity]["confidence"] is not None for arm in ARMS)}
    matched_prediction = {arm: _metrics([row for identity, row in scores[arm].items() if identity in matched_ids]) for arm in ARMS}
    matched_prediction.update(opportunities=len(matched_ids), calibration_common_opportunities=len(calibrated_ids),
                              calibration_common={arm: _metrics([row for identity, row in scores[arm].items()
                                                                if identity in calibrated_ids])["calibration"] for arm in ARMS})
    accuracy, magnitude, signed_error, profit = [], [], [], []
    for row in paired:
        day = _instant(row["prediction_at"], "prediction_at").astimezone(EASTERN).date().isoformat()
        left, right = scores["baseline"][row["id"]], scores["enhanced"][row["id"]]
        if row["id"] in matched_ids:
            accuracy.append((day, (right["direction_correct"] - left["direction_correct"]) * 100))
        actual = left["underlying_return_pct"]
        a, b = left["expected_underlying_return_pct"], right["expected_underlying_return_pct"]
        if a is not None and b is not None:
            magnitude.append((day, abs(abs(actual) - abs(b)) - abs(abs(actual) - abs(a))))
            signed_error.append((day, abs(actual - b) - abs(actual - a)))
        profit.append((day, pnls["enhanced"].get(row["id"], 0) - pnls["baseline"].get(row["id"], 0)))
    return {"opportunities_with_known_outcomes": len(rows), "paired_complete_analysis": len(paired),
            "prediction": predictions, "matched_prediction": matched_prediction, "simulations": simulations,
            "paired_differences_enhanced_minus_baseline": {
                "direction_accuracy_pp": _interval(accuracy, draws=draws),
                "absolute_move_magnitude_error_pp": _interval(magnitude, draws=draws),
                "absolute_signed_return_error_pp": _interval(signed_error, draws=draws),
                "net_pnl_usd_per_opportunity": _interval(profit, draws=draws)}}


def compare(opportunities, *, as_of, validation_start, test_start, test_end=None, initial_cash=30000,
            max_debit=500, max_symbol_pct=2, max_positions=3, slippage_bps=5,
            half_spread_bps=10, fee_per_side=0, bootstrap_samples=1000, allocation_cash_pct=None):
    """Compare old/new decisions on common opportunities without policy deployment.

    Each row supplies id, ticker, features_as_of, prediction_at, reference_price,
    optional batch_id/priority/horizon_sessions, and arms baseline/enhanced. An
    arm has status evaluated/unavailable, action buy/pass, and optional direction,
    expected_return_pct and confidence. A shared later outcome has entry_at,
    exit_at, label_available_at, entry_open, exit_open, optional benchmark opens,
    and daily_marks [{at,close,benchmark_close}]. Percent forecasts use percentage
    points. Prediction grading uses the original reference, not the later fill.

    Input outcomes are evaluation-only and must never enter analyst requests.
    Only fully labeled opportunities enter purged chronological cohorts. Missing
    arm analyses stay missing; an operational account simply makes no purchase.

    The opt-in allocation_cash_pct=10 is a separate, predeclared hypothetical
    cash-sizing sensitivity, not a production allocation or a tuned parameter.
    Defaults retain the frozen legacy $500/2% constraints unchanged.
    """
    cutoff = _instant(as_of, "as_of")
    settings = {key: _number(value, key, positive=key in {"initial_cash", "max_debit", "max_symbol_pct"})
                for key, value in {"initial_cash": initial_cash, "max_debit": max_debit,
                                   "max_symbol_pct": max_symbol_pct, "slippage_bps": slippage_bps,
                                   "half_spread_bps": half_spread_bps, "fee_per_side": fee_per_side}.items()}
    if (type(max_positions) is not int or not 1 <= max_positions <= 3 or settings["max_debit"] > 500
            or settings["max_symbol_pct"] > 2 or not 0 <= settings["slippage_bps"] <= 1000
            or not 0 <= settings["half_spread_bps"] <= 1000 or settings["fee_per_side"] < 0):
        raise ValueError("Comparison costs or risk constraints exceed the supported paper policy.")
    if type(bootstrap_samples) is not int or not 100 <= bootstrap_samples <= 10000:
        raise ValueError("Use 100–10,000 descriptive bootstrap samples.")
    settings["max_positions"] = max_positions
    if allocation_cash_pct is not None:
        allocation = _number(allocation_cash_pct, "allocation_cash_pct", positive=True)
        if allocation != 10:
            raise ValueError("Only the predeclared 10% hypothetical cash-allocation sensitivity is supported.")
        settings.pop("max_debit")
        settings.pop("max_symbol_pct")
        settings["allocation_cash_pct"] = allocation
        settings["sizing_mode"] = "hypothetical_10pct_available_cash_v1"
    settings["forecast_guard"] = {"maximum_reference_drift_pct": 1,
                                  "analysis_buy_requires_declared_up_forecast_above_pct": .25,
                                  "analysis_buy_target_must_remain_ahead": True,
                                  "simple_always_buy_baseline_has_no_model_target": True}
    rows = _prepare(opportunities, cutoff)
    if len({row["horizon_sessions"] for row in rows}) > 1:
        raise ValueError("Compare each fixed horizon separately.")
    known = [row for row in rows if row["known"]]
    split = chronological_split(known, validation_start=validation_start, test_start=test_start, test_end=test_end)
    canonical = json.dumps(opportunities, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()
    coverage = {arm: dict(Counter(row["arms"][arm]["status"] for row in rows)) for arm in ARMS}
    protocol = {"version": VERSION, "as_of": cutoff.isoformat(), "input_sha256": sha256(canonical).hexdigest(),
                "settings": settings, "validation_start": _instant(validation_start, "validation_start").isoformat(),
                "test_start": _instant(test_start, "test_start").isoformat(),
                "test_end": _instant(test_end, "test_end").isoformat() if test_end else None,
                "bootstrap_samples": bootstrap_samples}
    return {"version": VERSION, "as_of": cutoff.isoformat(), "input_sha256": sha256(canonical).hexdigest(),
            "protocol_sha256": sha256(json.dumps(protocol, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "horizon_sessions": rows[0]["horizon_sessions"] if rows else None,
            "execution": {**settings, "max_new_entry_attempts_per_batch": 1, "instrument": "long stock shares",
                          "entry": "shared next-session open plus assumed half-spread and slippage",
                          "exit": "shared planned open less assumed half-spread and slippage"},
            "coverage": {"opportunities": len(rows), "known_outcomes": len(known),
                         "pending_or_missing_outcomes": len(rows) - len(known), "arms": coverage},
            "chronology": {"validation_start": _instant(validation_start, "validation_start").isoformat(),
                           "test_start": _instant(test_start, "test_start").isoformat(),
                           "test_end": _instant(test_end, "test_end").isoformat() if test_end else None,
                           "excluded": split["excluded"]},
            "cohorts": {name: _cohort(split[name], cutoff=cutoff, settings=settings, draws=bootstrap_samples)
                        for name in ("train", "validation", "test")},
            "limitations": [
                "Historical proxy comparisons cannot establish that a richer AI research process is superior.",
                "The input producer must freeze rules and point-in-time evidence; timestamp checks cannot certify honest provenance.",
                "Daily-open modeled fills do not replay production intraday stops, targets, scheduled 10:30 exits or executable depth.",
                "Both arms and always-buy retain the 1% forecast-reference drift limit; model buys also need a declared positive direction/return and an unreached target. Deterministic proxy probabilities remain unknown.",
                "Spreads and slippage are shared assumptions; historical quote, impact, dividends and options data are absent.",
                "Missing AI research is reported separately from an investment pass; operational books hold cash when research is missing.",
                "SPY is a full-capital price benchmark; always-buy and cash baselines share the experimental capital constraints.",
                "Daily risk estimates require consecutive verified closes. Stale portfolio marks are excluded from sampled drawdown, which can understate between-observation losses.",
                "Paired day-cluster intervals remain descriptive; overlapping horizons, serial dependence and multiple testing remain.",
                "Cohorts reset to the same initial cash; no tuning, reinforcement learning, strategy promotion or live ledger writes occur.",
            ]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--validation-start", required=True)
    parser.add_argument("--test-start", required=True)
    parser.add_argument("--test-end")
    parser.add_argument("--half-spread-bps", type=float, default=10)
    parser.add_argument("--slippage-bps", type=float, default=5)
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        result = compare(payload["opportunities"], **vars(args))
    except (ValueError, TypeError, KeyError) as exc:
        parser.exit(2, f"Invalid paired evaluation input: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
