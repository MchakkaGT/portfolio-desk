"""Point-in-time descriptive evidence for the existing Paper Lab signal engine.

All features use completed observations available at their decision time. The
walk-forward experiment uses a frozen training prefix and an untouched later
holdout. Its close-to-close labels are research comparisons, never fills.
"""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite, log, sqrt
from statistics import mean, stdev

from .evaluation import _rate_interval
from .market_sessions import EASTERN, regular_close


VERSION = "signal-evidence-shadow-v1"
LOOKBACK = 50
MIN_COMPARABLES = 20
MIN_TRAIN_STATE = 5
MAX_HISTORY = 250


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Signal evidence needs a timezone-aware as_of timestamp.")
    return value.astimezone(timezone.utc)


def _number(value):
    if isinstance(value, bool):
        raise ValueError("Signal evidence prices must be finite positive numbers.")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Signal evidence prices must be finite positive numbers.") from None
    if not isfinite(number) or number <= 0:
        raise ValueError("Signal evidence prices must be finite positive numbers.")
    return number


def _round(value):
    return round(value, 6) if value is not None else None


def _normalize(history, cutoff):
    visible = {}
    for raw in history:
        if not isinstance(raw, dict):
            raise ValueError("Signal history must contain observations.")
        if raw.get("interpolated"):
            continue
        if raw.get("timestamp"):
            completed = _instant(raw["timestamp"])
            day = completed.astimezone(EASTERN).date()
        else:
            day = date.fromisoformat(raw["date"])
            # Conservatively make date-only daily observations available at
            # 16:00 Eastern, including when an early close occurred.
            completed = datetime.combine(day, time(16), EASTERN).astimezone(timezone.utc)
        if completed > cutoff:
            continue
        if day in visible:
            raise ValueError("Signal history contains a duplicate completed session.")
        visible[day] = {"date": day, "at": completed, "close": _number(raw.get("close")),
                        "benchmark": _number(raw["benchmark_close"]) if raw.get("benchmark_close") is not None else None}
    return [visible[day] for day in sorted(visible)[-MAX_HISTORY:]]


def _contiguous(rows, begin, end):
    observed = {row["date"] for row in rows[begin:end + 1]}
    day = rows[begin]["date"]
    while day <= rows[end]["date"]:
        session = regular_close(day) if 2026 <= day.year <= 2028 else day.weekday() < 5
        if session and day not in observed:
            return False
        day += timedelta(days=1)
    return True


def _return(first, last):
    return (last / first - 1) * 100


def _net(raw_return, costs_bps):
    # costs_bps is the total round-trip assumption, shared equally between the
    # entry and exit. Applying each side multiplicatively preserves debits.
    side = costs_bps / 20000
    return ((1 + raw_return / 100) * (1 - side) / (1 + side) - 1) * 100


def _quantile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    left = int(position)
    right = min(left + 1, len(ordered) - 1)
    return ordered[left] + (ordered[right] - ordered[left]) * (position - left)


def _describe(samples, costs_bps):
    raw = [sample["return"] for sample in samples]
    net = [_net(value, costs_bps) for value in raw]
    matched = [sample["benchmark"] for sample in samples if sample["benchmark"] is not None]
    n = len(net)
    average = mean(net) if net else None
    deviation = stdev(net) if n > 1 else None
    width = 1.96 * deviation / sqrt(n) if deviation is not None else None
    tail = _quantile(net, .1)
    losses = [value for value in net if value <= tail] if tail is not None else []
    wins = sum(value > 0 for value in net)
    equity = peak = 1.0
    drawdown = 0.0
    for value in net:
        equity *= 1 + value / 100
        peak = max(peak, equity)
        drawdown = max(drawdown, (1 - equity / peak) * 100)
    active = [_net(sample["return"], costs_bps) - sample["benchmark"] for sample in samples
              if sample["benchmark"] is not None]
    return {"sample_size": n, "mean_gross_return_pct": _round(mean(raw)) if raw else None,
            "mean_net_return_pct": _round(average), "median_net_return_pct": _round(_quantile(net, .5)),
            "mean_net_return_interval_95_pct": [_round(average - width), _round(average + width)] if width is not None else None,
            "net_return_std_pct": _round(deviation), "net_return_p05_pct": _round(_quantile(net, .05)),
            "net_return_p10_pct": _round(tail), "net_return_p90_pct": _round(_quantile(net, .9)),
            "expected_shortfall_10_pct": _round(mean(losses)) if losses else None,
            "profitable_fraction": _round(wins / n) if n else None,
            "profitable_fraction_interval_95": [_round(x) for x in _rate_interval(wins, n)] if n else None,
            "matched_spy_sample_size": len(matched),
            "mean_spy_price_return_pct": _round(mean(matched)) if matched else None,
            "mean_net_return_less_spy_pp": _round(mean(active)) if active else None,
            "sampled_compounded_return_pct": _round((equity - 1) * 100) if n else None,
            "sampled_max_drawdown_pct": _round(drawdown) if n else None,
            "round_trip_cost_bps": costs_bps,
            "cost_sensitivity": [{"round_trip_cost_bps": cost,
                                  "mean_net_return_pct": _round(mean(_net(value, cost) for value in raw)) if raw else None}
                                 for cost in sorted({costs_bps, max(25, costs_bps), max(50, costs_bps)})]}


def _state(rows, end):
    if end < LOOKBACK or not _contiguous(rows, end - LOOKBACK, end):
        return None
    subset = rows[end - LOOKBACK:end + 1]
    market = [row["benchmark"] for row in subset]
    if any(value is None for value in market):
        return None
    prices = [row["close"] for row in subset]
    momentum = _return(prices[-21], prices[-1])
    above = prices[-1] > mean(prices[-20:])
    stock_trend = "up" if above and momentum > 0 else "down" if not above and momentum < 0 else "mixed"
    market_momentum = _return(market[-21], market[-1])
    market_above = market[-1] > mean(market[-50:])
    regime = "risk_on" if market_above and market_momentum > 0 else "risk_off" if not market_above and market_momentum < 0 else "mixed"
    returns = [log(right / left) for left, right in zip(market[-21:], market[-20:])]
    vol = stdev(returns) * sqrt(252) * 100
    return {"market_trend": regime, "market_volatility": "high" if vol >= 30 else "ordinary",
            "stock_trend": stock_trend, "spy_volatility_20_annual_pct": _round(vol),
            "spy_momentum_20_pct": _round(market_momentum)}


def _key(state):
    return tuple(state[field] for field in ("market_trend", "market_volatility", "stock_trend"))


def _samples(rows, horizon, *, first=0, end=None, match=None):
    stop = len(rows) - 1 if end is None else end
    result = []
    next_start = first
    for index in range(first, stop - horizon + 1):
        if index < next_start or not _contiguous(rows, index, index + horizon):
            continue
        state = _state(rows, index)
        if match is not None and (state is None or _key(state) != match):
            continue
        finish = index + horizon
        left, right = rows[index], rows[finish]
        result.append({"index": index, "end_index": finish, "state": state,
                       "return": _return(left["close"], right["close"]),
                       "benchmark": _return(left["benchmark"], right["benchmark"])
                       if left["benchmark"] is not None and right["benchmark"] is not None else None})
        next_start = finish
    return result


def _timeframes(rows, cutoff):
    prices = [row["close"] for row in rows]
    daily = {f"momentum_{period}_pct": _round(_return(prices[-period - 1], prices[-1]))
             if len(prices) > period and _contiguous(rows, len(rows) - period - 1, len(rows) - 1) else None
             for period in (5, 20, 60)}
    for period in (20, 50):
        daily[f"distance_sma_{period}_pct"] = (_round(_return(mean(prices[-period:]), prices[-1]))
                                               if len(prices) >= period and
                                               _contiguous(rows, len(rows) - period, len(rows) - 1) else None)
    returns = ([log(b / a) for a, b in zip(prices[-21:], prices[-20:])]
               if len(prices) >= 21 and _contiguous(rows, len(rows) - 21, len(rows) - 1) else [])
    daily["volatility_20_annual_pct"] = _round(stdev(returns) * sqrt(252) * 100) if len(returns) == 20 else None
    groups = defaultdict(list)
    for row in rows:
        monday = row["date"] - timedelta(days=row["date"].weekday())
        # Wait for Friday 16:00 even on shortened or holiday weeks. This can
        # delay an observation, but cannot publish an incomplete week early.
        available = datetime.combine(monday + timedelta(days=4), time(16), EASTERN).astimezone(timezone.utc)
        if available <= cutoff:
            groups[monday].append(row)
    weeks = {}
    for monday, observations in groups.items():
        expected = []
        for offset in range(5):
            day = monday + timedelta(days=offset)
            if not 2026 <= day.year <= 2028 or regular_close(day):
                expected.append(day)
        if expected and {row["date"] for row in observations} == set(expected):
            weeks[monday] = observations[-1]
    last_week = max(weeks) if weeks else None
    weekly = {"completed_weeks": len(weeks),
              "last_completed_week": str(max(weeks)) if weeks else None,
              **{f"momentum_{period}_weeks_pct": _round(_return(weeks[last_week - timedelta(weeks=period)]["close"],
                                                               weeks[last_week]["close"]))
                 if last_week and all(last_week - timedelta(weeks=offset) in weeks for offset in range(period + 1))
                 else None for period in (4, 13)}}
    return {"daily": daily, "weekly": weekly}


def _holdout(rows, horizon, costs_bps):
    split = int(len(rows) * .7)
    if split <= LOOKBACK + horizon or len(rows) - split <= horizon:
        return {"status": "insufficient_history", "rule": "frozen_positive_training_state_mean",
                "training_windows": 0, "holdout_windows": 0, "selected_windows": 0}
    training = _samples(rows, horizon, first=LOOKBACK, end=split - 1)
    groups = defaultdict(list)
    for sample in training:
        if sample["state"] is not None:
            groups[_key(sample["state"])].append(sample)
    allowed = {key for key, samples in groups.items() if len(samples) >= MIN_TRAIN_STATE
               and mean(_net(sample["return"], costs_bps) for sample in samples) > 0}
    holdout = _samples(rows, horizon, first=split)
    chosen = [sample for sample in holdout if sample["state"] is not None and _key(sample["state"]) in allowed]
    return {"status": "evaluated" if holdout else "insufficient_history",
            "rule": "frozen_positive_training_state_mean", "parameters_fitted_on_holdout": False,
            "training_end": rows[split - 1]["at"].isoformat(), "holdout_start": rows[split]["at"].isoformat(),
            "training_windows": len(training), "training_states": len(groups), "eligible_training_states": len(allowed),
            "minimum_training_state_windows": MIN_TRAIN_STATE, "holdout_windows": len(holdout),
            "selected_windows": len(chosen), "rejected_windows": len(holdout) - len(chosen),
            "selected": _describe(chosen, costs_bps), "always_long_windows": _describe(holdout, costs_bps),
            "spy_price_windows": _describe([{"return": sample["benchmark"], "benchmark": sample["benchmark"]}
                                            for sample in holdout if sample["benchmark"] is not None], 0),
            "cash_return_pct": 0}


def analyze_history(history, *, as_of, horizon=3, costs_bps=10):
    """Describe comparable completed outcomes without changing the entry policy.

    costs_bps is a round-trip stock execution assumption. The caller should
    include spread and commissions when known. Missing historical quotes are
    disclosed, and cost sensitivity avoids presenting one assumption as fact.
    """
    cutoff = _instant(as_of)
    if type(horizon) is not int or not 1 <= horizon <= 20:
        raise ValueError("Evidence horizon must be 1–20 completed sessions.")
    if isinstance(costs_bps, bool) or not isinstance(costs_bps, (int, float)) or not isfinite(costs_bps) or not 0 <= costs_bps <= 1000:
        raise ValueError("Round-trip cost must be finite and between zero and 1000 basis points.")
    rows = _normalize(history, cutoff)
    current = _state(rows, len(rows) - 1) if rows else None
    match = _key(current) if current else None
    comparable = _samples(rows, horizon, first=LOOKBACK, match=match) if match else []
    # Match swing_scenarios' backwards-from-latest partition so the baseline
    # keeps the current engine's actual sample phase.
    unconditional = _samples(rows, horizon, first=(len(rows) - 1) % horizon) if rows else []
    eligible = len(comparable) >= MIN_COMPARABLES
    buy_hold = (_net(_return(rows[0]["close"], rows[-1]["close"]), costs_bps) if len(rows) > 1 else None)
    spy_hold = (_return(rows[0]["benchmark"], rows[-1]["benchmark"])
                if len(rows) > 1 and rows[0]["benchmark"] is not None and rows[-1]["benchmark"] is not None else None)
    return {"version": VERSION, "mode": "historical_shadow", "as_of": cutoff.isoformat(),
            "last_completed_at": rows[-1]["at"].isoformat() if rows else None, "history_sessions": len(rows),
            "horizon_sessions": horizon, "multi_timeframe": _timeframes(rows, cutoff), "regime": current,
            "conditional": {"status": "descriptive_sample_available" if eligible else "insufficient_comparables",
                            "eligible": eligible, "minimum_samples": MIN_COMPARABLES,
                            "matched_on": ["market_trend", "market_volatility", "stock_trend"],
                            **_describe(comparable, costs_bps)},
            "unconditional": {"basis": "legacy_last_close_anchored_nonoverlapping_windows", **_describe(unconditional, costs_bps)},
            "baselines": {"buy_and_hold_net_return_pct": _round(buy_hold), "spy_price_return_pct": _round(spy_hold),
                          "cash_return_pct": 0},
            "walk_forward": _holdout(rows, horizon, costs_bps),
            "limitations": [
                "Historical shadow evidence does not change the active trading policy or establish a profitable edge.",
                "Close-to-close labels differ from live quote entries and scheduled intraday exits; stops and targets are not replayed.",
                "Historical spreads, option premiums, dividends and point-in-time fundamentals are unavailable in this input.",
                "Costs are assumptions; sensitivity includes higher costs. Confidence intervals are descriptive normal/Wilson approximations.",
                "Nonoverlapping windows reduce label overlap; market dependence, current-universe selection and multiple testing remain.",
                "Sparse comparable states stay ineligible. Weekly observations wait until Friday close and missing inputs remain unknown.",
            ]}
