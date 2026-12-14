"""Review completed paper trades against their original plans and observations."""

from datetime import datetime
from decimal import Decimal
from statistics import mean


EXECUTION_REVIEW = "scheduled-paper-execution-review-v1"
FORECAST_REVIEW = "scheduled-paper-forecast-review-v1"
COHORTS = ("shares", "long_calls", "long_puts")


def _decimal(value):
    return None if value is None else Decimal(str(value))


def _quote_time(execution):
    as_of = (execution.get("quote") or {}).get("as_of")
    return datetime.fromisoformat(as_of) if as_of else None


def _execution_feedback(trade):
    prediction = trade["prediction"]
    entry = trade["entry_execution"]
    exit_execution = trade["exit_execution"]
    reason = exit_execution["reason"]
    checks, risks, unknowns = [], [], []
    if (entry.get("validation") or {}).get("can_paper_trade") is True:
        checks.append("A passing pre-entry validation was saved with the fill.")
    else:
        unknowns.append("No passing pre-entry validation was saved with this fill.")
    budget = _decimal(prediction.get("max_loss_usd"))
    if budget is None:
        unknowns.append("The original prediction did not state a maximum loss budget.")
    else:
        paid = Decimal(entry["entry_cost"])
        if paid <= budget:
            checks.append("The recorded entry debit was within the original loss budget.")
        else:
            risks.append("The recorded entry debit exceeded the original loss budget.")

    planned = prediction.get("exit_after")
    as_of = _quote_time(exit_execution)
    if reason == "time" and planned and as_of:
        delay = (as_of - datetime.fromisoformat(planned)).total_seconds()
        if delay < 0:
            risks.append("The timed exit used a quote observed before the original exit time.")
        else:
            checks.append(f"The timed exit used a quote {delay:.1f} seconds after the original exit time.")
    elif reason in {"stop_loss", "take_profit"}:
        threshold = _decimal(prediction.get(reason + "_pct"))
        bid = _decimal((exit_execution.get("quote") or {}).get("bid"))
        if threshold is None or bid is None:
            unknowns.append("The original exit threshold or observed bid was unavailable for audit.")
        else:
            quoted_value = bid * Decimal(entry["quantity"]) * trade["instrument"]["multiplier"]
            change = (quoted_value / Decimal(entry["entry_cost"]) - 1) * 100
            met = change <= -threshold if reason == "stop_loss" else change >= threshold
            (checks if met else risks).append(
                "The recorded bid met the original exit threshold." if met
                else "The recorded bid did not meet the original exit threshold."
            )
    elif reason == "expiration_cash_equivalent":
        checks.append("The option used the ledger's modeled expiration settlement.")
        if planned and as_of and as_of > datetime.fromisoformat(planned):
            risks.append("The original exit time passed before the expiration settlement.")
    else:
        unknowns.append("The recorded close does not establish that an original exit rule triggered.")

    result = f"The simulated trade returned {trade['return_pct']}% net of modeled costs (P&L {trade['realized_pnl']})."
    if trade.get("benchmark_return_pct") is not None:
        result += f" SPY moved {trade['benchmark_return_pct']}% over the matched trade interval."
    else:
        unknowns.append("Matched SPY observations were unavailable for this trade.")
    if trade.get("expected_return_error_pct") is not None:
        result += f" The net return differed from the forecast by {trade['expected_return_error_pct']} percentage points (actual less expected)."
    if checks:
        result += " " + " ".join(checks)
    unknowns.append("The return alone does not establish why the thesis succeeded or failed.")
    return {"assessment": result, "risks_missed": risks, "unknowns": unknowns}


def _forecast_feedback(trade, observation):
    prediction = trade["prediction"]
    direction = observation.get("actual_direction")
    correct = observation.get("direction_correct")
    result = (
        f"The first recorded horizon observation was {observation['underlying_return_pct']}% "
        f"({direction}) versus the original {prediction['direction']} forecast."
    )
    supported, refuted = [], []
    if type(correct) is bool:
        (supported if correct else refuted).append("The original directional forecast at the stated horizon.")
    miss = observation.get("expected_return_error_pct")
    if miss is not None:
        result += f" The underlying move differed from the forecast by {miss} percentage points (actual less expected)."
    delay = (datetime.fromisoformat(observation["observed_at"]) - datetime.fromisoformat(observation["target_at"])).total_seconds()
    if delay > 0:
        result += f" The underlying observation arrived {delay:.1f} seconds after the forecast horizon."
    if correct is True and Decimal(trade["realized_pnl"]) < 0:
        result += " The directional forecast matched the observation, while the simulated execution lost money."
    return {"assessment": result, "assumptions_supported": supported, "assumptions_refuted": refuted,
            "unknowns": ["A single observation cannot establish an investing edge or isolate a catalyst."]}


def _cohort(instrument):
    if instrument.get("kind") == "stock":
        return "shares"
    if instrument.get("kind") == "option" and instrument.get("option_type") in {"call", "put"}:
        return "long_" + instrument["option_type"] + "s"
    return None


def _first_observation(prediction):
    return next(iter(prediction.get("observations", [])), {})


def _mean(values):
    return round(float(mean(values)), 4) if values else None


def learning_context(summary):
    """Summarize forward paper evidence without symbols, dates, amounts or individual records."""
    rows = []
    for group in COHORTS:
        predictions = [p for p in summary.get("predictions", []) if _cohort(p["instrument"]) == group]
        trades = [t for t in summary.get("trade_history", []) if _cohort(t["instrument"]) == group]
        forecasts = [_first_observation(p) for p in predictions]
        directions = [o["direction_correct"] for o in forecasts if type(o.get("direction_correct")) is bool]
        errors = [abs(Decimal(o["expected_return_error_pct"])) for o in forecasts if o.get("expected_return_error_pct") is not None]
        returns = [Decimal(t["return_pct"]) for t in trades]
        active = [Decimal(t["active_return_pct"]) for t in trades if t.get("active_return_pct") is not None]
        correct_trades = [t for t in trades if _first_observation(t["prediction"]).get("direction_correct") is True]
        rows.append({"instrument_group": group, "predictions": len(predictions),
                     "direction_observations": len(directions), "correct_directions": sum(directions),
                     "magnitude_observations": len(errors), "mean_absolute_magnitude_error_pp": _mean(errors),
                     "closed_trades": len(returns), "profitable_trades": sum(r > 0 for r in returns),
                     "mean_net_trade_return_pct": _mean(returns), "matched_spy_trades": len(active),
                     "mean_trade_return_less_spy_pp": _mean(active),
                     "closed_trades_with_correct_direction": len(correct_trades),
                     "losses_with_correct_direction": sum(Decimal(t["realized_pnl"]) < 0 for t in correct_trades)})
    return {"scope": "forward paper observations and closed simulated trades",
            "cohorts": rows,
            "interpretation": "Descriptive only. Samples can be small, overlapping and dependent. Use as research questions, not as a trading signal or a policy update."}


def review_closed_trades(book, *, summary=None):
    """Append each available review once. A forecast may mature after an early close."""
    if summary is None:
        summary = book.summary()
    saved = []
    for trade in summary.get("trade_history", []):
        reviewed = {r.get("automated_policy") for r in trade.get("reviews", [])}
        if EXECUTION_REVIEW not in reviewed:
            saved.append(book.review(trade["id"], _execution_feedback(trade), automated_policy=EXECUTION_REVIEW)["id"])
        observation = _first_observation(trade["prediction"])
        if FORECAST_REVIEW not in reviewed and observation.get("underlying_return_pct") is not None:
            saved.append(book.review(trade["id"], _forecast_feedback(trade, observation), automated_policy=FORECAST_REVIEW)["id"])
    return {"review_ids": saved, "learning_context": learning_context(summary)}
