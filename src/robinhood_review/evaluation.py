"""Evaluate forward paper evidence and split point-in-time labeled data."""

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
from math import isfinite, sqrt
from statistics import mean, median, stdev
from zoneinfo import ZoneInfo


EASTERN = ZoneInfo("America/New_York")


def _instant(value, field):
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a timestamp with a time zone.") from None
    if instant.utcoffset() is None:
        raise ValueError(f"{field} must include a time zone.")
    return instant.astimezone(timezone.utc)


def _unique_id(row, seen):
    value = row.get("id")
    if type(value) not in {int, str} or value == "":
        raise ValueError("Each record requires an integer or nonempty text id.")
    if str(value) in seen:
        raise ValueError(f"Duplicate evaluation record id: {value}.")
    seen.add(str(value))


def chronological_split(records, *, validation_start, test_start, test_end=None):
    """Split labels by decision time and purge labels unavailable at boundaries.

    Rows provide id, features_as_of (latest feature publication time),
    prediction_at, outcome_at, and optionally label_available_at (defaults to
    outcome_at). A test end is exclusive. Calling this cannot certify that
    timestamps were assigned honestly or that the test set was never consulted.
    """
    validation = _instant(validation_start, "validation_start")
    test = _instant(test_start, "test_start")
    end = _instant(test_end, "test_end") if test_end is not None else None
    if validation >= test or (end is not None and test >= end):
        raise ValueError("Split boundaries must be in strictly increasing order.")

    result = {"train": [], "validation": [], "test": [], "excluded": []}
    timed_rows = []
    seen = set()
    for row in records:
        _unique_id(row, seen)
        feature = _instant(row.get("features_as_of"), "features_as_of")
        predicted = _instant(row.get("prediction_at"), "prediction_at")
        outcome = _instant(row.get("outcome_at"), "outcome_at")
        available = _instant(row.get("label_available_at", outcome), "label_available_at")
        if not feature <= predicted < outcome <= available:
            raise ValueError("Require features_as_of <= prediction_at < outcome_at <= label_available_at.")
        timed_rows.append((predicted, available, row))

    for predicted, available, row in sorted(timed_rows, key=lambda entry: entry[0]):
        if predicted < validation:
            period, boundary = "train", validation
        elif predicted < test:
            period, boundary = "validation", test
        elif end is None or predicted < end:
            period, boundary = "test", end
        else:
            result["excluded"].append({"id": row["id"], "reason": "outside_test_period"})
            continue
        if boundary is not None and available >= boundary:
            result["excluded"].append({"id": row["id"], "reason": "label_crosses_boundary"})
        else:
            result[period].append(row)
    return result


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _average(values):
    return mean(values) if values else None


def _paired(records, first, second):
    pairs = []
    for row in records:
        x, y = _number(row.get(first)), _number(row.get(second))
        if x is not None and y is not None:
            pairs.append((x, y))
    return pairs


def _calibration(records):
    groups = defaultdict(list)
    for row in records:
        confidence = _number(row.get("confidence"))
        correct = row.get("direction_correct")
        if isinstance(correct, bool) and confidence is not None and 0 <= confidence <= 1:
            groups[min(4, int(confidence * 5))].append((confidence, int(correct)))
    pairs = [pair for group in groups.values() for pair in group]
    return {
        "count": len(pairs),
        "brier_score": _average([(p - y) ** 2 for p, y in pairs]),
        "bins": [
            {"confidence_low": bucket / 5, "confidence_high": (bucket + 1) / 5,
             "count": len(group), "mean_confidence": mean(p for p, _ in group),
             "fraction_correct": mean(y for _, y in group)}
            for bucket, group in sorted(groups.items())
        ],
    }


def _rate_interval(successes, sample):
    """Return the approximate 95% Wilson interval for an observed proportion."""
    if not sample:
        return None
    fraction = successes / sample
    z = 1.959963984540054
    denominator = 1 + z ** 2 / sample
    center = (fraction + z ** 2 / (2 * sample)) / denominator
    radius = z * sqrt((fraction * (1 - fraction) + z ** 2 / (4 * sample)) / sample) / denominator
    return [max(0, center - radius), min(1, center + radius)]


def _metrics(rows):
    returns = [value for row in rows if (value := _number(row.get("return_pct"))) is not None]
    winners = sum(value > 0 for value in returns)
    losers = sum(value < 0 for value in returns)
    direction = [row["direction_correct"] for row in rows if isinstance(row.get("direction_correct"), bool)]
    pairs = _paired(rows, "return_pct", "benchmark_return_pct")
    forecasts = _paired(rows, "return_pct", "expected_return_pct")
    underlying_forecasts = _paired(rows, "underlying_return_pct", "expected_underlying_return_pct")
    holding_pairs = _paired(rows, "holding_days", "planned_holding_days")
    iv_changes = [value for row in rows if (value := _number(row.get("implied_volatility_change"))) is not None]
    return {
        "prediction_count": len(rows),
        "completed_trade_count": len(returns),
        "win_count": winners,
        "loss_count": losers,
        "flat_count": len(returns) - winners - losers,
        "win_fraction": winners / len(returns) if returns else None,
        "mean_return_pct": _average(returns),
        "median_return_pct": median(returns) if returns else None,
        "trade_return_std_dev_pct": stdev(returns) if len(returns) >= 2 else None,
        "worst_return_pct": min(returns, default=None),
        "direction_count": len(direction),
        "direction_accuracy": _average(direction),
        "direction_correct_count": sum(direction),
        "direction_accuracy_interval_95": _rate_interval(sum(direction), len(direction)),
        "benchmark_pair_count": len(pairs),
        "mean_active_return_pct": _average([actual - benchmark for actual, benchmark in pairs]),
        "forecast_pair_count": len(forecasts),
        "mean_forecast_return_pct": _average([expected for _, expected in forecasts]),
        "mean_realized_return_for_forecasts_pct": _average([actual for actual, _ in forecasts]),
        "mean_absolute_forecast_error_pct": _average([abs(actual - expected) for actual, expected in forecasts]),
        "underlying_forecast_pair_count": len(underlying_forecasts),
        "mean_absolute_underlying_forecast_error_pct": _average([
            abs(actual - expected) for actual, expected in underlying_forecasts
        ]),
        "mean_absolute_move_magnitude_error_pct": _average([
            abs(abs(actual) - abs(expected)) for actual, expected in underlying_forecasts
        ]),
        "holding_pair_count": len(holding_pairs),
        "mean_holding_difference_days": _average([actual - planned for actual, planned in holding_pairs]),
        "option_iv_pair_count": len(iv_changes),
        "mean_option_iv_change_pp": _average([change * 100 for change in iv_changes]),
        "calibration": _calibration(rows),
    }


def strategy_evidence(records, *, group_by="strategy"):
    """Describe distinct forward-paper predictions with separate coverage counts.

    Use one row per original prediction, with id, mode='forward_paper',
    prediction_at, and outcome_available_at whenever scoring an outcome.
    Optional outcome metrics are net return_pct, matched benchmark_return_pct,
    expected_return_pct for the instrument, direction_correct, and probability
    confidence that the declared direction is correct. Percent returns use
    percentage points, probability values use 0–1. Pending predictions remain in
    the sample; backtests and retrospective rows are excluded.
    """
    if group_by not in {"strategy", "ticker", "regime", "model_version", "judgment_version", "horizon_days"}:
        raise ValueError("Group evidence by strategy, ticker, regime, model_version, judgment_version, or horizon_days.")
    selected, grouped, seen = [], defaultdict(list), set()
    excluded = 0
    for row in records:
        if row.get("mode") != "forward_paper":
            excluded += 1
            continue
        _unique_id(row, seen)
        predicted = _instant(row.get("prediction_at"), "prediction_at")
        if (row.get("return_pct") is not None or row.get("underlying_return_pct") is not None
                or isinstance(row.get("direction_correct"), bool)):
            if _instant(row.get("outcome_available_at"), "outcome_available_at") <= predicted:
                raise ValueError("An outcome must become available after its prediction.")
        selected.append(row)
        grouped[str(row.get(group_by) or "Unspecified")].append(row)
    return {
        "mode": "forward_paper",
        "group_by": group_by,
        "overall": _metrics(selected),
        "groups": [{"group": key, **_metrics(grouped[key])} for key in sorted(grouped)],
        "excluded_non_forward_count": excluded,
        "limitations": [
            "Paper performance is evidence, not proof of reliability or a live trading edge.",
            "Returns are per completed trade after modeled costs. Equal-weight trade averages are not portfolio returns.",
            "Missing outcomes and benchmark quotes are excluded from their own metrics. Unresolved predictions still count.",
            "Trades can share catalysts or market exposure. These descriptive summaries do not establish statistical significance.",
        ],
    }


def _observation(row):
    # Preserve the first observation as recorded. Appended reviews do not
    # rewrite historical scoring, even when they supply a different quote later.
    return next(iter(row.get("observations", [])), {})


def _trade_pnl(trades):
    pnl = [value for trade in trades if (value := _number(trade.get("realized_pnl"))) is not None]
    wins = [value for value in pnl if value > 0]
    losses = [value for value in pnl if value < 0]
    return {
        "closed_trade_count": len(trades), "net_pnl_sample_count": len(pnl),
        "realized_net_pnl": round(sum(pnl), 2) if len(pnl) == len(trades) else None,
        "winning_trade_count": len(wins), "losing_trade_count": len(losses),
        "flat_trade_count": len(pnl) - len(wins) - len(losses),
        "win_fraction": len(wins) / len(pnl) if pnl else None,
        "win_fraction_interval_95": _rate_interval(len(wins), len(pnl)),
        "average_win": _average(wins), "average_loss": _average(losses),
    }


def _equity_points(summary):
    points = {}
    for snapshot in summary.get("equity_history", []):
        equity = _number(snapshot.get("equity"))
        if equity is None or equity < 0 or not snapshot.get("created_at"):
            continue
        at = _instant(snapshot["created_at"], "equity snapshot time")
        points[at] = equity
    return sorted(points.items())


def _concentration(summary, equity):
    positions = summary.get("open_positions", [])
    symbol_values = defaultdict(float)
    marked = 0
    for position in positions:
        symbol = position.get("instrument", {}).get("symbol")
        value = _number(position.get("market_value"))
        if symbol and value is not None and value >= 0:
            symbol_values[symbol] += value
            marked += 1
    symbol = None
    weight = None
    if equity is not None and equity > 0 and marked == len(positions):
        symbol = max(sorted(symbol_values), key=symbol_values.get, default=None)
        weight = symbol_values[symbol] / equity * 100 if symbol is not None else 0.0
    return {"open_position_count": len(positions), "marked_position_count": marked,
            "largest_symbol": symbol, "largest_symbol_weight_pct": weight}


def _portfolio_performance(summary):
    initial = _number(summary.get("initial_cash"))
    current_equity = _number(summary.get("equity"))
    points = _equity_points(summary)
    latest_at, latest_equity = (None, current_equity) if current_equity is not None else (
        points[-1] if points else (None, None)
    )
    equity_by_day = {at.astimezone(EASTERN).date(): equity for at, equity in points}
    daily = list(equity_by_day.values())
    step_returns = [(end / start - 1) * 100 for start, end in zip(daily, daily[1:]) if start > 0]
    benchmark = summary.get("benchmark") or {}
    comparable = ((_number(benchmark.get("samples")) or 0) >= 2
                  and _number(benchmark.get("portfolio_return_pct")) is not None)
    return {
        "equity": latest_equity,
        "valuation_source": "saved_snapshot" if latest_at else "current" if latest_equity is not None else None,
        "valuation_at": latest_at.isoformat() if latest_at else None,
        "net_pnl": round(latest_equity - initial, 2) if latest_equity is not None and initial is not None else None,
        "net_total_return_pct": (latest_equity / initial - 1) * 100
        if latest_equity is not None and initial is not None and initial > 0 else None,
        "risk": {
            "max_drawdown_pct": _number(summary.get("max_drawdown_pct")),
            "equity_snapshot_count": len(points), "sampled_day_count": len(daily),
            "return_sample_count": len(step_returns),
            "sampled_period_volatility_pct": stdev(step_returns) if len(step_returns) >= 2 else None,
            "concentration": _concentration(summary, current_equity),
        },
        "matched_benchmark": {
            **benchmark,
            "cash_return_pct": 0.0 if comparable else None,
            "active_return_vs_cash_pct": _number(benchmark.get("portfolio_return_pct")) if comparable else None,
        },
    }


def paper_evidence(summary):
    """Project a paper ledger summary into comparable forward evidence."""
    trades = {}
    for trade in summary.get("trade_history", []):
        prediction_id = trade["prediction_id"]
        if prediction_id in trades:
            raise ValueError("Multiple completed positions share one paper prediction.")
        trades[prediction_id] = trade
    predictions = summary.get("predictions", [])
    rows = []
    for prediction in predictions:
        pred = prediction.get("prediction", prediction)
        if not isinstance(pred, Mapping):
            continue
        trade = trades.get(pred.get("id"), {})
        observed = _observation(prediction)
        candidates = [when for when in (
            trade.get("closed_at"), observed.get("created_at") or observed.get("recorded_at") or observed.get("observed_at")
        ) if when is not None]
        holding_seconds = _number(trade.get("outcome", {}).get("holding_seconds"))
        planned_holding_days = pred.get("horizon_days")
        if pred.get("exit_after") and trade.get("opened_at"):
            planned_holding_days = (_instant(pred["exit_after"], "exit_after")
                                    - _instant(trade["opened_at"], "opened_at")).total_seconds() / 86400
        rows.append({
            "id": pred.get("id"), "mode": "forward_paper",
            "prediction_at": pred.get("created_at"),
            "outcome_available_at": max(candidates, key=lambda x: _instant(x, "outcome")) if candidates else None,
            "strategy": pred.get("strategy"), "ticker": pred.get("symbol"),
            "regime": pred.get("regime"), "model_version": pred.get("model_version"),
            "judgment_version": pred.get("judgment_version") or pred.get("evidence", {}).get("judgment_version"),
            "horizon_days": pred.get("horizon_days"),
            "confidence": pred.get("confidence"), "direction_correct": observed.get("direction_correct"),
            "return_pct": trade.get("return_pct"), "benchmark_return_pct": trade.get("benchmark_return_pct"),
            "expected_return_pct": pred.get("expected_return_pct"),
            "underlying_return_pct": observed.get("underlying_return_pct"),
            "expected_underlying_return_pct": pred.get("expected_underlying_return_pct"),
            "holding_days": holding_seconds / 86400 if holding_seconds is not None else None,
            "planned_holding_days": planned_holding_days,
            "implied_volatility_change": trade.get("implied_volatility_change"),
        })
    result = strategy_evidence(rows)
    result["trading"] = _trade_pnl(list(trades.values()))
    result["portfolio"] = _portfolio_performance(summary)
    result["limitations"].extend([
        "Rate intervals assume independent observations. Shared market exposure can make them overconfident.",
        "Volatility uses successive saved Eastern day valuations without annualization. Gaps can span multiple sessions.",
    ])
    for group in ("strategy", "ticker", "regime", "model_version", "judgment_version", "horizon_days"):
        result[f"by_{group}"] = result["groups"] if group == "strategy" else strategy_evidence(rows, group_by=group)["groups"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("paper", help="Read a paper summary JSON object from stdin.")
    split = commands.add_parser("split", help="Split point-in-time records from a JSON array on stdin.")
    split.add_argument("--validation-start", required=True)
    split.add_argument("--test-start", required=True)
    split.add_argument("--test-end")
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        if args.command == "paper" and isinstance(payload, dict):
            result = paper_evidence(payload)
        elif args.command == "split" and isinstance(payload, list):
            result = chronological_split(payload, validation_start=args.validation_start,
                                         test_start=args.test_start, test_end=args.test_end)
        else:
            raise ValueError("Use a paper summary object or a split records array, respectively.")
        print(json.dumps(result, indent=2, allow_nan=False))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"Evaluation: {exc}\n")


if __name__ == "__main__":
    main()
