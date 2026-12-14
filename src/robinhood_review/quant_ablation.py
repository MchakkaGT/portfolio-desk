"""Frozen historical quantitative gate ablation; not a replay of either AI analyst.

The baseline approximates the existing empirical scenario and technical gates.
The enhanced arm additionally applies the existing descriptive regime shadow
gate. Neither arm fetches information, opens positions, or changes a policy.
"""

import argparse
from datetime import date, datetime, time, timezone
import json
from math import isfinite
from statistics import mean
import sys

from .market_sessions import EASTERN, regular_close
from .paper_discovery import _evaluate
from .paper_policy import swing_scenarios
from .quant import technical_analysis
from .signal_evidence import analyze_history


VERSION = "frozen-quant-gate-ablation-v1"
BASELINE = "legacy-empirical-technical-proxy-v1"
ENHANCED = "legacy-plus-regime-shadow-gate-proxy-v1"


def _instant(raw):
    value = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("Historical ablation requires timezone-aware timestamps.")
    return value.astimezone(timezone.utc)


def _number(raw):
    if isinstance(raw, bool):
        raise ValueError("Expected a finite numerical historical observation.")
    value = float(raw)
    if not isfinite(value):
        raise ValueError("Expected a finite numerical historical observation.")
    return value


def _normalize(history, cutoff):
    result = {}
    for raw in history:
        if not isinstance(raw, dict):
            raise ValueError("Historical observations must be objects.")
        stamp = (_instant(raw["timestamp"]) if raw.get("timestamp") else
                 datetime.combine(date.fromisoformat(raw["date"]), time(16), EASTERN).astimezone(timezone.utc))
        # An unavailable future bar must not affect current features or validation.
        if stamp > cutoff or raw.get("interpolated"):
            continue
        day = stamp.astimezone(EASTERN).date()
        if raw.get("date") and raw["date"] != day.isoformat():
            raise ValueError("Daily observation date and availability timestamp disagree.")
        close = regular_close(day) if 2026 <= day.year <= 2028 else time(16)
        if close is None or stamp < datetime.combine(day, close, EASTERN):
            raise ValueError("Only completed regular-session observations are supported.")
        row = {key: _number(raw[key]) for key in ("open", "high", "low", "close", "volume")}
        if (min(row["open"], row["low"], row["close"]) <= 0 or row["volume"] < 0 or
                row["low"] > min(row["open"], row["close"]) or row["high"] < max(row["open"], row["close"])):
            raise ValueError("Historical OHLCV ranges are invalid.")
        if day in result:
            raise ValueError("Historical input contains duplicate sessions.")
        result[day] = {**row, "date": day.isoformat(), "timestamp": stamp.isoformat()}
    return result


def _direction(expected):
    return None if expected is None else "up" if expected > .25 else "down" if expected < -.25 else "flat"


def _legacy(history, horizon):
    if horizon == 3:
        # Use the actual existing function rather than an independently invented rule.
        scenarios, count = swing_scenarios(history)
        return sum(float(row["move_pct"]) * float(row["weight"]) for row in scenarios), count
    # Exploratory longer holding periods need at least 20 windows. They are not
    # deployed policies; 80 observations cannot supply 20 ten-session returns.
    prices = [row["close"] for row in history]
    endpoints = list(reversed(prices[::-horizon]))
    moves = [(right / left - 1) * 100 for left, right in zip(endpoints, endpoints[1:])]
    if len(moves) < 20 or not any(move < 0 for move in moves) or not any(move > 0 for move in moves):
        raise ValueError("At least 20 completed nonoverlapping windows and both directions are required.")
    return mean(moves), len(moves)


def _arms(prefix, reference_days, *, at, horizon, costs_bps, buy_friction, sell_friction):
    history_size = max(80, 20 * horizon + 1)
    selected = prefix[-history_size:]
    features = {"version": VERSION, "historical_window_sessions": history_size,
                "legacy_samples": None, "legacy_mean_gross_pct": None, "legacy_mean_net_pct": None,
                "conditional_samples": None, "conditional_mean_gross_pct": None,
                "conditional_mean_net_pct": None, "conditional_mean_interval_95_pct": None,
                "market_regime": None, "technical_signals": None, "research_priority_score": None}
    expected = {"baseline": None, "enhanced": None}
    unavailable = {name: {"status": "unavailable", "action": None, "direction": None,
                          "expected_return_pct": None, "confidence": None,
                          "reason": "incomplete_matched_history"} for name in ("baseline", "enhanced")}
    if (len(selected) < history_size or [row["date"] for row in selected] !=
            [day.isoformat() for day in reference_days[-history_size:]]):
        return unavailable, features
    signals = technical_analysis(selected, as_of=at)["signals"]
    _, priority_score, _, _, _, _ = _evaluate("proxy", selected,
        {row["date"]: row["benchmark_close"] for row in prefix}, at)
    features["research_priority_score"] = priority_score
    directional = [value for value in signals.values() if value in {"bullish", "bearish"}]
    technical_support = len(directional) >= 2 and "bullish" in directional
    features["technical_signals"] = signals
    liquid = selected[-1]["close"] >= 5 and mean(row["close"] * row["volume"] for row in selected[-20:]) >= 5_000_000
    try:
        gross, count = _legacy(selected, horizon)
    except ValueError:
        unavailable = {name: {**arm, "reason": "legacy_scenarios_unavailable"} for name, arm in unavailable.items()}
        return unavailable, features
    net = ((1 + gross / 100) * sell_friction / buy_friction - 1) * 100
    historical = analyze_history(prefix, as_of=at, horizon=horizon, costs_bps=costs_bps)
    conditional = historical["conditional"]
    interval = conditional["mean_net_return_interval_95_pct"]
    features.update(legacy_samples=count, legacy_mean_gross_pct=gross, legacy_mean_net_pct=net,
                    conditional_samples=conditional["sample_size"],
                    conditional_mean_gross_pct=conditional["mean_gross_return_pct"],
                    conditional_mean_net_pct=conditional["mean_net_return_pct"],
                    conditional_mean_interval_95_pct=interval, market_regime=historical["regime"])
    expected.update(baseline=gross, enhanced=conditional["mean_gross_return_pct"])
    baseline_buy = liquid and technical_support and net > 0
    enhanced_buy = baseline_buy and conditional["eligible"] and interval is not None and interval[0] > 0
    baseline_reason = ("price_or_liquidity_floor" if not liquid else "technical_support_absent" if not technical_support
                       else "legacy_expected_net_return_nonpositive" if net <= 0 else "legacy_gates_satisfied")
    enhanced_reason = (baseline_reason if not baseline_buy else "insufficient_comparable_windows" if not conditional["eligible"]
                       else "conditional_lower_interval_not_positive" if not enhanced_buy else "regime_shadow_gate_satisfied")
    return {name: {"version": BASELINE if name == "baseline" else ENHANCED, "status": "evaluated",
                   "action": "buy" if take else "pass", "direction": _direction(expected[name]),
                   "expected_return_pct": expected[name], "confidence": None, "reason": reason}
            for name, take, reason in (("baseline", baseline_buy, baseline_reason),
                                       ("enhanced", enhanced_buy, enhanced_reason))}, features


def build_opportunities(histories, *, as_of, horizon=3, first_decision="2026-02-02",
                        half_spread_bps=10, slippage_bps=5):
    """Produce common Monday-close opportunities for paired_evaluation.compare.

    Decisions use only the completed historical prefix. Outcomes, if known, are
    separate fields. Next-session-open entry and horizon-later-open exit are a
    shared execution proxy, with historical depth and intraday exits unavailable.
    """
    cutoff, first = _instant(as_of), date.fromisoformat(first_decision)
    if type(horizon) is not int or horizon not in {3, 5, 10}:
        raise ValueError("Supported research horizons are 3, 5 and 10 sessions.")
    half, slip = _number(half_spread_bps) / 10000, _number(slippage_bps) / 10000
    if not 0 <= half < .1 or not 0 <= slip < .1:
        raise ValueError("Cost assumptions must be between zero and 1000 basis points per side.")
    if not isinstance(histories, dict) or "SPY" not in histories:
        raise ValueError("A common SPY daily series is required.")
    normalized = {symbol: _normalize(rows, cutoff) for symbol, rows in histories.items()}
    spy, opportunities = normalized["SPY"], []
    days = sorted(spy)
    buy_friction, sell_friction = (1 + half) * (1 + slip), (1 - half) * (1 - slip)
    # Exact equivalent of the shared simulator's two multiplicative frictions.
    # signal_evidence uses symmetric sides; this conversion preserves their ratio.
    costs_bps = 20000 * (buy_friction - sell_friction) / (buy_friction + sell_friction)
    for index, day in enumerate(days):
        if day < first or day.weekday() != 0:
            continue
        for symbol, stock in normalized.items():
            if symbol == "SPY" or day not in stock:
                continue
            at = max(_instant(stock[day]["timestamp"]), _instant(spy[day]["timestamp"]))
            prefix = [{**stock[known], "benchmark_close": spy[known]["close"]}
                      for known in days[:index + 1] if known in stock and
                      _instant(stock[known]["timestamp"]) <= at and _instant(spy[known]["timestamp"]) <= at]
            arms, features = _arms(prefix, days[:index + 1], at=at, horizon=horizon, costs_bps=costs_bps,
                                   buy_friction=buy_friction, sell_friction=sell_friction)
            outcome = None
            end = index + 1 + horizon
            if end < len(days) and all(known in stock for known in days[index:end + 1]):
                entry_day, exit_day = days[index + 1], days[end]
                entry_at = datetime.combine(entry_day, time(9, 30), EASTERN).astimezone(timezone.utc)
                exit_at = datetime.combine(exit_day, time(9, 30), EASTERN).astimezone(timezone.utc)
                label = max(_instant(stock[exit_day]["timestamp"]), _instant(spy[exit_day]["timestamp"]))
                outcome = {"entry_at": entry_at.isoformat(), "exit_at": exit_at.isoformat(),
                           "label_available_at": label.isoformat(), "entry_open": stock[entry_day]["open"],
                           "exit_open": stock[exit_day]["open"], "benchmark_entry_open": spy[entry_day]["open"],
                           "benchmark_exit_open": spy[exit_day]["open"],
                           # Earlier observed closes connect the common valuation
                           # grid across Monday holidays, including cash days.
                           # They precede this outcome's availability time.
                           "daily_marks": [{"at": datetime.combine(known, regular_close(known) or time(16), EASTERN).astimezone(timezone.utc).isoformat(),
                                            "close": stock[known]["close"], "benchmark_close": spy[known]["close"]}
                                           for known in days[max(0, index - 10):end + 1] if known in stock]}
            opportunities.append({"id": f"quant-proxy:{horizon}:{symbol}:{day.isoformat()}", "ticker": symbol,
                                  "prediction_at": at.isoformat(), "features_as_of": at.isoformat(),
                                  "reference_price": stock[day]["close"], "benchmark_reference_price": spy[day]["close"],
                                  "horizon_sessions": horizon, "batch_id": f"quant-proxy:{horizon}:{day.isoformat()}",
                                  "priority": -features["research_priority_score"] if features["research_priority_score"] is not None else 0,
                                  "producer_version": VERSION, "features": features,
                                  "arms": arms, "outcome": outcome})
    return opportunities


def specification(horizon=3):
    return {"version": VERSION, "kind": "historical_deterministic_gate_ablation_without_AI",
            "horizon_sessions": horizon, "decision_grid": "Completed Monday sessions; no replacement on Monday holidays.",
            "priority": "Existing technical research score, without unavailable historical fundamental adjustments; same in both arms.",
            "baseline": BASELINE, "enhanced": ENHANCED,
            "baseline_history_sessions": max(80, 20 * horizon + 1),
            "enhanced_gate": {"minimum_comparable_windows": 20, "lower_mean_interval_95_above_pct": 0},
            "training": "No fitting or parameter search by this producer; regime state and rule are frozen.",
            "limitations": [
                "This approximates empirical/technical gates; it does not replay the original or enhanced AI analyst.",
                "It excludes historical news, current fundamentals and analyst targets because point-in-time vintages are absent.",
                "Current-universe convenience selection and missing decision-day bars can introduce selection/survivorship bias.",
                "Historical close-to-close means are forecast proxies for a close-to-later-open label; confidence/calibration is unknown.",
                "Next-session-open entries and later-open exits differ from real quotes, ATR stops/targets and production 10:30 exits.",
                "Exploratory five/ten-session horizons extend history to maintain20 windows and do not change live holding periods.",
                "Applying the shadow gate as a hard proxy filter is an ablation, not the current enhanced live policy.",
            ]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--horizon", type=int, choices=(3, 5, 10), default=3)
    parser.add_argument("--first-decision", default="2026-02-02")
    parser.add_argument("--half-spread-bps", type=float, default=10)
    parser.add_argument("--slippage-bps", type=float, default=5)
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        rows = build_opportunities(payload["histories"], **vars(args))
    except (ValueError, TypeError, KeyError) as exc:
        parser.exit(2, f"Historical ablation unavailable: {exc}\n")
    print(json.dumps({**specification(args.horizon), "opportunities": rows}, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
