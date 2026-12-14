"""Deterministic market indicators and long-only strategy scenario analysis.

Normalized bars must be labeled with their completion time. Scenario weights
are assumptions, not predictions; this module does not establish a trade edge.
"""

from datetime import datetime, time, timezone
from math import erf, exp, isfinite, log, sqrt
from statistics import fmean, median, pstdev, stdev
from zoneinfo import ZoneInfo


EASTERN = ZoneInfo("America/New_York")
YEAR_SECONDS = 365 * 24 * 60 * 60


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Use an ISO 8601 timestamp with timezone.")
    return value.astimezone(timezone.utc)


def _number(value):
    if isinstance(value, bool):
        raise ValueError("Expected a finite number.")
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Expected a finite number.") from None
    if not isfinite(n):
        raise ValueError("Expected a finite number.")
    return n


def _optional(value):
    return None if value is None else _number(value)


def _out(value):
    return None if value is None else round(value, 8)


def _average(values, period):
    return fmean(values[-period:]) if len(values) >= period else None


def _smooth(values, period, alpha):
    if len(values) < period:
        return []
    smoothed = [fmean(values[:period])]
    for value in values[period:]:
        smoothed.append(alpha * value + (1 - alpha) * smoothed[-1])
    return smoothed


def _last(values):
    return values[-1] if values else None


def _ema(values, period):
    return _smooth(values, period, 2 / (period + 1))


def normalize_daily_bars(bars):
    """Map Robinhood regular daily bars, labeled at the start of the UTC date."""
    for bar in bars:
        if bar is None:
            continue
        session_date = _time(bar["begins_at"]).date()
        # 4 p.m. Eastern is deliberately conservative on early-close sessions.
        # The date is the UTC label, not the prior evening in New York.
        if bar.get("session") not in {"reg", None, ""}:
            raise ValueError("Expected Robinhood regular-session daily bars.")
        yield {
            "timestamp": datetime.combine(session_date, time(16), EASTERN).isoformat(),
            "interpolated": bool(bar.get("interpolated")),
            "open": bar.get("open_price"), "high": bar.get("high_price"),
            "low": bar.get("low_price"), "close": bar.get("close_price"),
            "volume": bar.get("volume"),
        }


def technical_analysis(bars, *, as_of=None, periods_per_year=252):
    """Compute indicators over completed, observed OHLCV bars up to as_of.

    Timeframes and corporate action adjustments must be consistent across the
    input. periods_per_year defaults to the usual daily regular-session rate.
    """
    as_of = _time(as_of if as_of is not None else datetime.now(timezone.utc))
    periods_per_year = _number(periods_per_year)
    if periods_per_year <= 0:
        raise ValueError("Periods per year must be positive.")
    clean = {}
    skipped_future = skipped_interpolated = 0
    for bar in bars:
        if bar is None:
            continue
        if bar.get("interpolated"):
            skipped_interpolated += 1
            continue
        stamp = _time(bar.get("timestamp"))
        if stamp > as_of:
            skipped_future += 1
            continue
        if stamp in clean:
            raise ValueError("Duplicate bar completion timestamp.")
        o, h, low, c, volume = (_number(bar.get(field)) for field in ("open", "high", "low", "close", "volume"))
        if low <= 0 or not (low <= min(o, c) <= max(o, c) <= h) or volume < 0:
            raise ValueError("Invalid OHLCV range or volume.")
        clean[stamp] = (o, h, low, c, volume)
    dates = sorted(clean)
    rows = [clean[stamp] for stamp in dates]
    closes = [row[3] for row in rows]
    volume = [row[4] for row in rows]
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    gain = _last(_smooth([max(0, n) for n in diffs], 14, 1 / 14))
    loss = _last(_smooth([max(0, -n) for n in diffs], 14, 1 / 14))
    rsi = None if gain is None else 100 * gain / (gain + loss) if gain + loss else 50
    true_ranges = [max(row[1] - row[2], abs(row[1] - prior[3]), abs(row[2] - prior[3]))
                   for prior, row in zip(rows, rows[1:])]
    ema_fast, ema_slow = _ema(closes, 12), _ema(closes, 26)
    macd_series = [a - b for a, b in zip(ema_fast[14:], ema_slow)]
    macd, macd_signal = _last(macd_series), _last(_ema(macd_series, 9))
    bb_mid = _average(closes, 20)
    bb_dev = 2 * pstdev(closes[-20:]) if bb_mid is not None else None
    log_returns = [log(b / a) for a, b in zip(closes, closes[1:])]
    prior = rows[-21:-1]
    baseline_volume = _average(volume[:-1], 20)
    latest_close = _last(closes)
    sma_20 = _average(closes, 20)
    histogram = macd - macd_signal if macd_signal is not None else None
    latest_bar = rows[-1] if rows else None
    patterns = []
    if latest_bar:
        o, h, low, c, _ = latest_bar
        if h > low and abs(c - o) <= .1 * (h - low):
            patterns.append("doji")
        if len(rows) > 1:
            po, _, _, pc, _ = rows[-2]
            if pc < po and c > o and o <= pc and c >= po:
                patterns.append("bullish_engulfing")
            if pc > po and c < o and o >= pc and c <= po:
                patterns.append("bearish_engulfing")
    signals = {}
    for name, measure in (
        ("close_vs_sma20", latest_close - sma_20 if sma_20 is not None else None),
        ("macd_histogram", histogram),
        ("rsi_vs_50", rsi - 50 if rsi is not None else None),
    ):
        signals[name] = None if measure is None else "bullish" if measure > 0 else "bearish" if measure < 0 else "neutral"
    return {
        "as_of": as_of.isoformat(),
        "last_bar_at": dates[-1].isoformat() if dates else None,
        "last_bar_age_seconds": int((as_of - dates[-1]).total_seconds()) if dates else None,
        "bar_count": len(rows),
        "skipped_future": skipped_future,
        "skipped_interpolated": skipped_interpolated,
        "last_close": _out(latest_close),
        "sma": {str(period): _out(_average(closes, period)) for period in (20, 50, 200)},
        "ema": {"12": _out(_last(ema_fast)), "26": _out(_last(ema_slow))},
        "rsi_14": _out(rsi),
        "atr_14": _out(_last(_smooth(true_ranges, 14, 1 / 14))),
        "macd": {"line": _out(macd), "signal": _out(macd_signal), "histogram": _out(histogram)},
        "bollinger_20": {"lower": _out(bb_mid - bb_dev) if bb_mid is not None else None,
                         "middle": _out(bb_mid),
                         "upper": _out(bb_mid + bb_dev) if bb_mid is not None else None},
        "prior_20_bar_range": {"support": _out(min(row[2] for row in prior)) if len(prior) == 20 else None,
                               "resistance": _out(max(row[1] for row in prior)) if len(prior) == 20 else None},
        "momentum_20_pct": _out((latest_close / closes[-21] - 1) * 100) if len(closes) >= 21 else None,
        "historical_volatility_20_annual_pct": _out(stdev(log_returns[-20:]) * sqrt(periods_per_year) * 100)
        if len(log_returns) >= 20 else None,
        "volume": {"last": _last(volume), "prior_average_20": _out(baseline_volume),
                   "relative_to_prior_20": _out(volume[-1] / baseline_volume) if baseline_volume else None},
        "candlestick_patterns": patterns,
        "signals": signals,
    }


def earnings_history(events, *, as_of):
    """Summarize verified release and pre/post prices known by the cutoff.

    Estimates and actuals are compared as provided. Callers must supply an
    estimate vintage available before each release. Prices are paired only when
    their timestamps strictly bracket the release and precede the cutoff.
    """
    as_of = _time(as_of)
    observed, seen = [], set()
    for event in events:
        release = _time(event.get("release_at"))
        if release > as_of or event.get("verified") is False:
            continue
        if release in seen:
            raise ValueError("Duplicate earnings release timestamp.")
        seen.add(release)
        row = {"release_at": release.isoformat()}
        for name in ("eps", "revenue"):
            est, actual = (_optional(event.get(f"{name}_{field}")) for field in ("estimate", "actual"))
            observed_at = _time(event[f"{name}_actual_at"]) if event.get(f"{name}_actual_at") else release
            estimate_at = _time(event[f"{name}_estimate_at"]) if event.get(f"{name}_estimate_at") else None
            if estimate_at and estimate_at >= release:
                est = None
            if observed_at > as_of:
                actual = None
            row[f"{name}_estimate"], row[f"{name}_actual"] = est, actual
            row[f"{name}_estimate_vintage_verified"] = bool(est is not None and estimate_at and estimate_at < release)
            row[f"{name}_surprise_pct"] = _out((actual - est) / abs(est) * 100) if est and actual is not None else None
        pre, post = (_optional(event.get(f"{name}_close")) for name in ("pre", "post"))
        pre_at, post_at = (_time(event[f"{name}_close_at"]) if event.get(f"{name}_close_at") else None
                           for name in ("pre", "post"))
        row["reaction_pct"] = _out((post / pre - 1) * 100) if pre and post and pre > 0 and post > 0 and (
            pre_at and post_at and pre_at < release < post_at <= as_of
        ) else None
        observed.append(row)
    observed.sort(key=lambda event: event["release_at"])
    moves = [row["reaction_pct"] for row in observed if row["reaction_pct"] is not None]
    return {"events": observed, "sample_size": len(moves),
            "median_absolute_move_pct": _out(median(map(abs, moves))) if moves else None,
            "mean_absolute_move_pct": _out(fmean(map(abs, moves))) if moves else None,
            "mean_directional_move_pct": _out(fmean(moves)) if moves else None}


def earnings_move_comparison(history, candidate_report):
    """Compare an observed straddle premium proxy with historical absolute moves."""
    implied = _optional(candidate_report.get("implied_straddle_move_proxy_pct"))
    median_move = _optional(history.get("median_absolute_move_pct"))
    moves = [abs(_number(row["reaction_pct"])) for row in history.get("events", [])
             if row.get("reaction_pct") is not None]
    available = implied is not None and bool(moves)
    return {
        "sample_size": len(moves),
        "historical_median_absolute_move_pct": _out(median_move),
        "implied_straddle_move_proxy_pct": _out(implied),
        "implied_minus_historical_median_pp": _out(implied - median_move)
        if available and median_move is not None else None,
        "historical_moves_exceeding_implied": sum(move > implied for move in moves) if available else None,
        "note": "The straddle premium includes time value and is not a fill or event probability. A historical exceedance count is descriptive, not proof of an edge.",
    }


def european_option_value(kind, spot, strike, years, iv, rate=0, dividend_yield=0):
    """European BSM sensitivity estimate per share, not an executable quote."""
    spot, strike, years, iv, rate, dividend_yield = map(_number, (spot, strike, years, iv, rate, dividend_yield))
    if kind not in {"call", "put"} or spot <= 0 or strike <= 0 or years < 0 or iv < 0:
        raise ValueError("Invalid option pricing inputs.")
    if years == 0:
        return max(0, spot - strike if kind == "call" else strike - spot)
    adjusted_spot, adjusted_strike = spot * exp(-dividend_yield * years), strike * exp(-rate * years)
    if iv == 0:
        return max(0, adjusted_spot - adjusted_strike if kind == "call" else adjusted_strike - adjusted_spot)
    width = iv * sqrt(years)
    d1 = (log(spot / strike) + (rate - dividend_yield + iv * iv / 2) * years) / width
    d2 = d1 - width

    def cdf(value):
        return (1 + erf(value / sqrt(2))) / 2

    if kind == "call":
        return max(0, adjusted_spot * cdf(d1) - adjusted_strike * cdf(d2))
    return max(0, adjusted_strike * cdf(-d2) - adjusted_spot * cdf(-d1))


def _detail_value(value):
    if isinstance(value, float) and not isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value[:160]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return value.isoformat() if isinstance(value, datetime) else type(value).__name__


def _reason_detail(code, category, message, observed=None, threshold=None):
    return {"code": code, "category": category, "message": message,
            "observed": {name: _detail_value(value) for name, value in (observed or {}).items()},
            "threshold": threshold or {}}


class _CandidateRuleError(ValueError):
    def __init__(self, code, category, message, observed=None, threshold=None):
        super().__init__(message)
        self.detail = _reason_detail(code, category, message, observed, threshold)


def _block(result, code, category, message, observed=None, threshold=None):
    result["reasons"].append(message)
    result["reason_details"].append(_reason_detail(code, category, message, observed, threshold))


def _candidate_input(value, field, parser=_number, *, category="input"):
    try:
        return parser(value)
    except (OverflowError, TypeError, ValueError) as exc:
        code, expected = ("invalid_timestamp", "ISO 8601 timestamp with timezone") if parser is _time else (
            "invalid_number", "finite number")
        raise _CandidateRuleError(code, category, str(exc), {"field": field, "value": value},
                                  {"expected": expected}) from None


def _quote(quote, as_of, freshness, quantity, spread_limit, field):
    timestamp = _candidate_input(quote.get("timestamp"), f"{field}.timestamp", _time, category="liquidity")
    age = (as_of - timestamp).total_seconds()
    if age < 0 or age > freshness:
        raise _CandidateRuleError("quote_age", "liquidity", "Quote is stale or occurs after the analysis time.",
                                  {"field": field, "age_seconds": age, "timestamp": timestamp, "as_of": as_of},
                                  {"min_age_seconds": 0, "max_age_seconds": freshness})
    bid, ask, bid_size, ask_size = (_candidate_input(quote.get(name), f"{field}.{name}", category="liquidity")
                                   for name in ("bid", "ask", "bid_size", "ask_size"))
    if bid <= 0 or ask < bid:
        raise _CandidateRuleError("quote_prices", "liquidity", "A valid positive bid and ask are required.",
                                  {"field": field, "bid": bid, "ask": ask},
                                  {"bid_must_exceed": 0, "ask_must_equal_or_exceed": "bid"})
    if min(bid_size, ask_size) < quantity:
        raise _CandidateRuleError("quote_depth", "liquidity", "Displayed quote depth is below the candidate size.",
                                  {"field": field, "bid_size": bid_size, "ask_size": ask_size},
                                  {"min_bid_size": quantity, "min_ask_size": quantity})
    spread_pct = (ask - bid) / ((ask + bid) / 2) * 100
    if spread_pct > spread_limit:
        raise _CandidateRuleError("quote_spread", "liquidity", "Bid/ask spread exceeds the limit.",
                                  {"field": field, "spread_pct": spread_pct, "bid": bid, "ask": ask},
                                  {"max_spread_pct": spread_limit})
    return bid, ask, spread_pct


def validate_candidate(candidate):
    """Apply deterministic market/risk gates and stress a long-only strategy.

    Required keys for orders: as_of, exit_at, strategy, symbol, quantity,
    spot, fee_per_unit, slippage_bps, cash_available, portfolio_value,
    existing_symbol_exposure, max_loss, max_concentration_pct, scenario_source
    and scenarios. See the README for the normalized input schema. A pass
    is an explicit zero-exposure comparator.
    """
    if not isinstance(candidate, dict):
        raise ValueError("Expected a strategy object.")
    strategy = candidate.get("strategy")
    if strategy == "pass":
        return {"strategy": strategy, "status": "pass", "can_paper_trade": False, "reasons": [], "reason_details": [],
                "entry_cost": 0, "max_loss": 0, "scenario_expected_pnl": 0}
    result = {"strategy": strategy, "status": "blocked", "can_paper_trade": False, "reasons": [], "reason_details": []}
    try:
        return _validate(candidate, result)
    except _CandidateRuleError as exc:
        result["reasons"].append(str(exc))
        result["reason_details"].append(exc.detail)
    except (AttributeError, OverflowError, TypeError, ValueError, ZeroDivisionError) as exc:
        _block(result, "invalid_candidate_input", "input", str(exc), {"error_type": type(exc).__name__})
    return result


def _validate(candidate, result):
    strategy = result["strategy"]
    if strategy not in {"shares", "call", "put", "straddle"}:
        raise _CandidateRuleError("invalid_strategy", "input", "Use shares, call, put, straddle, or pass.",
                                  {"strategy": strategy}, {"allowed": ["shares", "call", "put", "straddle", "pass"]})
    symbol = candidate.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise _CandidateRuleError("missing_ticker", "input", "A ticker is required.",
                                  {"symbol": symbol}, {"expected": "nonempty ticker"})
    as_of, exit_at = (_candidate_input(candidate.get(field), field, _time) for field in ("as_of", "exit_at"))
    if exit_at <= as_of:
        raise _CandidateRuleError("invalid_exit_time", "timing", "Planned exit must follow the analysis time.",
                                  {"exit_at": exit_at, "as_of": as_of}, {"exit_after": as_of.isoformat()})
    quantity = _candidate_input(candidate.get("quantity"), "quantity")
    fee = _candidate_input(candidate.get("fee_per_unit"), "fee_per_unit")
    slippage_bps = _candidate_input(candidate.get("slippage_bps"), "slippage_bps")
    slippage = slippage_bps / 10000
    cash, portfolio, exposure, risk_cap = (
        _candidate_input(candidate.get(field), field) for field in
        ("cash_available", "portfolio_value", "existing_symbol_exposure", "max_loss")
    )
    concentration = candidate.get("max_concentration_pct")
    warning = candidate.get("concentration_warning_pct")
    if concentration is not None or warning is None:
        concentration = _candidate_input(concentration, "max_concentration_pct")
    if warning is not None:
        warning = _candidate_input(warning, "concentration_warning_pct")
    freshness = _candidate_input(candidate.get("quote_max_age_seconds", 120), "quote_max_age_seconds")
    spread_limit = _candidate_input(candidate.get("max_spread_pct", 10 if strategy != "shares" else 1), "max_spread_pct")
    if not (quantity > 0 and fee >= 0 and 0 <= slippage < 1 and cash >= 0 and portfolio > 0
            and exposure >= 0 and risk_cap > 0 and (concentration is None or 0 < concentration <= 100)
            and (warning is None or 0 < warning <= 100) and 0 < freshness <= 300
            and 0 <= spread_limit <= 100):
        raise _CandidateRuleError(
            "invalid_order_limits", "input", "Invalid quantity, transaction assumptions, or risk limits.",
            {"quantity": quantity, "fee_per_unit": fee, "slippage_bps": slippage_bps, "cash_available": cash,
             "portfolio_value": portfolio, "existing_symbol_exposure": exposure, "max_loss": risk_cap,
             "max_concentration_pct": concentration, "quote_max_age_seconds": freshness, "max_spread_pct": spread_limit},
            {"quantity_above": 0, "fee_per_unit_min": 0, "slippage_bps_min": 0, "slippage_bps_below": 10000,
             "cash_available_min": 0, "portfolio_value_above": 0, "existing_symbol_exposure_min": 0,
             "max_loss_above": 0, "max_concentration_pct_above": 0, "max_concentration_pct_max": 100,
             "quote_max_age_seconds_above": 0, "quote_max_age_seconds_max": 300,
             "max_spread_pct_min": 0, "max_spread_pct_max": 100})
    spot_quote = candidate.get("spot") or {}
    spot = _candidate_input(spot_quote.get("price"), "spot.price", category="liquidity")
    spot_stamp = _candidate_input(spot_quote.get("timestamp"), "spot.timestamp", _time, category="liquidity")
    spot_age = (as_of - spot_stamp).total_seconds()
    if spot <= 0 or spot_age < 0 or spot_age > freshness:
        raise _CandidateRuleError(
            "underlying_quote", "liquidity", "Underlying price is stale, invalid, or occurs after the analysis time.",
            {"field": "spot", "price": spot, "age_seconds": spot_age, "timestamp": spot_stamp, "as_of": as_of},
            {"price_must_exceed": 0, "min_age_seconds": 0, "max_age_seconds": freshness})

    legs = []
    implied_move = None
    if strategy == "shares":
        bid, ask, spread = _quote(candidate.get("equity_quote") or {}, as_of, freshness, quantity, spread_limit, "equity_quote")
        legs = [{"bid": bid, "ask": ask, "spread_pct": spread, "multiplier": 1}]
    else:
        if not quantity.is_integer():
            raise _CandidateRuleError("invalid_option_quantity", "input", "Option positions must use whole contracts.",
                                      {"quantity": quantity}, {"expected": "whole contracts"})
        raw_legs = candidate.get("legs") or []
        kinds = sorted(leg.get("kind") or "" for leg in raw_legs)
        expected_kinds = ["call", "put"] if strategy == "straddle" else [strategy]
        if kinds != expected_kinds:
            raise _CandidateRuleError("invalid_option_legs", "input", "Option leg count or direction does not match the strategy.",
                                      {"leg_count": len(kinds), "kinds": ", ".join(map(str, kinds))},
                                      {"leg_count": len(expected_kinds), "kinds": expected_kinds})
        for leg in raw_legs:
            field = f"{leg['kind']}_leg"
            bid, ask, spread = _quote(leg, as_of, freshness, quantity, spread_limit, field)
            strike, iv, multiplier = (_candidate_input(leg.get(name), f"{field}.{name}")
                                      for name in ("strike", "implied_volatility", "multiplier"))
            expiry = _candidate_input(leg.get("expires_at"), f"{field}.expires_at", _time)
            if strike <= 0 or iv <= 0 or multiplier != 100 or expiry <= as_of or exit_at > expiry:
                raise _CandidateRuleError(
                    "invalid_option_terms", "input",
                    "Standard equity options need positive strike and IV, a 100 multiplier, and exit by expiration.",
                    {"field": field, "strike": strike, "implied_volatility": iv, "multiplier": multiplier,
                     "expires_at": expiry, "as_of": as_of, "exit_at": exit_at},
                    {"strike_above": 0, "implied_volatility_above": 0, "multiplier": 100,
                     "expiration_after": as_of.isoformat(), "expiration_at_or_after": exit_at.isoformat()})
            legs.append({"kind": leg["kind"], "strike": strike, "iv": iv, "expiry": expiry,
                         "bid": bid, "ask": ask, "spread_pct": spread, "multiplier": multiplier})
        if strategy == "straddle":
            if any(legs[0][field] != legs[1][field] for field in ("strike", "expiry")):
                raise _CandidateRuleError(
                    "mismatched_straddle_terms", "input", "A straddle requires the same strike and expiration for both legs.",
                    {"first_strike": legs[0]["strike"], "second_strike": legs[1]["strike"],
                     "first_expiration": legs[0]["expiry"], "second_expiration": legs[1]["expiry"]},
                    {"matching_strike_required": True, "matching_expiration_required": True})
            # Common descriptive proxy: midpoint straddle as percent of spot.
            # Estimate of event plus time value, not a probability or a fill.
            implied_move = sum((leg["bid"] + leg["ask"]) / 2 for leg in legs) / spot * 100
    earnings_at = _candidate_input(candidate["earnings_at"], "earnings_at", _time) if candidate.get("earnings_at") else None
    if earnings_at is not None and not (as_of < earnings_at < exit_at):
        _block(result, "earnings_release_window", "timing", "An earnings candidate must have a future release before the planned exit.",
               {"earnings_at": earnings_at}, {"release_after": as_of.isoformat(), "release_before": exit_at.isoformat()})

    entry = quantity * sum(leg["ask"] * (1 + slippage) * leg["multiplier"] + fee for leg in legs)
    worst_loss = entry + quantity * fee * len(legs)
    risk_pct = (exposure + entry) / portfolio * 100
    result.update({"symbol": symbol.strip().upper(), "entry_cost": _out(entry), "max_loss": _out(worst_loss),
                   "capital_at_risk_concentration_pct": _out(risk_pct),
                   "option_exposure_method": "premium_at_risk" if strategy != "shares" else None,
                   "spreads_pct": [_out(leg["spread_pct"]) for leg in legs],
                   "implied_straddle_move_proxy_pct": _out(implied_move),
                   "as_of": as_of.isoformat(), "exit_at": exit_at.isoformat()})
    if entry > cash:
        _block(result, "insufficient_cash", "risk", "Simulated cash is below the estimated entry cost.",
               {"entry_cost_usd": entry}, {"available_cash_usd": cash})
    if worst_loss > risk_cap:
        _block(result, "maximum_loss", "risk", "Maximum modeled loss exceeds the risk budget.",
               {"modeled_loss_usd": worst_loss}, {"max_loss_usd": risk_cap})
    if warning is not None and risk_pct > warning:
        result["warnings"] = [{"code": "symbol_concentration", "observed_pct": _out(risk_pct),
                               "threshold_pct": warning, "would_block": False}]
    if concentration is not None:
        result["max_concentration_pct"] = concentration
        if risk_pct > concentration:
            _block(result, "symbol_concentration", "risk", "Proposed symbol concentration exceeds the limit.",
                   {"proposed_concentration_pct": risk_pct, "existing_exposure_usd": exposure, "portfolio_value_usd": portfolio},
                   {"max_concentration_pct": concentration})
    if strategy != "shares":
        # At expiration compare intrinsic value with total debit plus modeled
        # close fees. This is a payoff level, not an exercise or fill model.
        premium = worst_loss / quantity / legs[0]["multiplier"]
        strike = legs[0]["strike"]
        result["expiration_breakevens"] = {
            "lower": _out(strike - premium) if strategy in {"put", "straddle"} and strike >= premium else None,
            "upper": _out(strike + premium) if strategy in {"call", "straddle"} else None,
        }

    technical = candidate.get("technical") or {}
    raw_signals = technical.get("signals", {})
    signals = {name: direction for name, direction in raw_signals.items() if direction in {"bullish", "bearish", "neutral"}}
    directional = [value for value in signals.values() if value != "neutral"]
    result["technical_signals"] = signals
    result["technical_agreement"] = "insufficient" if len(directional) < 2 else "mixed" if (
        len(set(directional)) > 1) else "aligned"
    candidate_direction = {"shares": "bullish", "call": "bullish", "put": "bearish"}.get(strategy)
    if candidate_direction:
        result["technical_supporting_count"] = directional.count(candidate_direction)
        result["technical_opposing_count"] = len(directional) - result["technical_supporting_count"]
        if len(directional) >= 2 and not result["technical_supporting_count"]:
            _block(result, "opposing_technicals", "technical", "All usable directional signals oppose the proposed direction.",
                   {"candidate_direction": candidate_direction, "supporting_count": result["technical_supporting_count"],
                    "opposing_count": result["technical_opposing_count"], "directional_count": len(directional)},
                   {"min_supporting_count": 1, "applies_at_directional_count": 2})
    if technical.get("last_bar_at"):
        latest_bar = _candidate_input(technical["last_bar_at"], "technical.last_bar_at", _time, category="technical")
        age = (as_of - latest_bar).total_seconds()
        max_age = 7 * 24 * 60 * 60
        if not 0 <= age <= max_age:
            _block(result, "technical_age", "technical", "Technical input is stale or occurs after the analysis time.",
                   {"age_seconds": age, "last_bar_at": latest_bar, "as_of": as_of},
                   {"min_age_seconds": 0, "max_age_seconds": max_age})
    else:
        _block(result, "missing_technical_bar", "technical", "Completed technical inputs are missing.",
               {"last_bar_at": technical.get("last_bar_at")}, {"completed_bar_required": True})
    if result["technical_agreement"] == "insufficient":
        _block(result, "insufficient_technicals", "technical", "Technical inputs do not contain enough usable signals.",
               {"directional_count": len(directional)}, {"min_directional_count": 2})

    source = candidate.get("scenario_source")
    scenarios = candidate.get("scenarios") or []
    has_source = isinstance(source, str) and bool(source.strip())
    if not has_source or len(scenarios) < 2:
        _block(result, "missing_scenario_inputs", "scenario", "Specify multiple weighted scenarios and describe their source.",
               {"scenario_count": len(scenarios) if isinstance(scenarios, (list, tuple)) else None,
                "scenario_source_provided": has_source}, {"min_scenario_count": 2, "scenario_source_required": True})
        return result
    outcomes, weights, moves, raw_pnl = [], [], [], []
    rate, dividend_yield = (_candidate_input(candidate.get(field, 0), field, category="scenario")
                           for field in ("rate", "dividend_yield"))
    if abs(rate) > 1 or not 0 <= dividend_yield <= 1:
        raise _CandidateRuleError("invalid_model_rates", "scenario", "Rate and dividend yield must be decimal rates within the model limits.",
                                  {"rate": rate, "dividend_yield": dividend_yield},
                                  {"min_rate": -1, "max_rate": 1, "min_dividend_yield": 0, "max_dividend_yield": 1})
    for index, row in enumerate(scenarios):
        move, weight = (_candidate_input(row.get(field), f"scenarios[{index}].{field}", category="scenario")
                        for field in ("move_pct", "weight"))
        if move <= -100 or not 0 < weight <= 1:
            raise _CandidateRuleError("invalid_scenario_move_or_weight", "scenario",
                                      "Each scenario needs a move above −100% and a positive probability no greater than one.",
                                      {"scenario_index": index, "move_pct": move, "weight": weight},
                                      {"move_pct_above": -100, "weight_above": 0, "max_weight": 1})
        next_spot = spot * (1 + move / 100)
        proceeds = baseline_proceeds = 0
        iv_multiplier = None
        for leg in legs:
            if strategy == "shares":
                # Subtract half the observed spread from the hypothesized mid-price.
                exit_price = next_spot - (leg["ask"] - leg["bid"]) / 2
                exit_slippage = slippage
            else:
                years = (leg["expiry"] - exit_at).total_seconds() / YEAR_SECONDS
                iv_multiplier = _candidate_input(row.get("iv_multiplier"), f"scenarios[{index}].iv_multiplier",
                                                 category="scenario") if years else 1
                if iv_multiplier < 0:
                    raise _CandidateRuleError("invalid_iv_multiplier", "scenario", "IV multiplier must be nonnegative.",
                                              {"scenario_index": index, "iv_multiplier": iv_multiplier},
                                              {"min_iv_multiplier": 0})
                theoretical = european_option_value(leg["kind"], next_spot, leg["strike"], years,
                                                    leg["iv"] * iv_multiplier, rate, dividend_yield)
                half_spread = (leg["ask"] - leg["bid"]) / 2 if years else 0
                exit_price = theoretical - half_spread
                exit_slippage = slippage if years else 0
                constant_iv = european_option_value(leg["kind"], next_spot, leg["strike"], years,
                                                    leg["iv"], rate, dividend_yield)
                baseline_proceeds += max(0, constant_iv - half_spread) * (1 - exit_slippage) * leg["multiplier"] - fee
            proceeds += max(0, exit_price) * (1 - exit_slippage) * leg["multiplier"] - fee
        pnl = quantity * proceeds - entry
        raw_pnl.append(pnl)
        outcomes.append({"move_pct": move, "weight": weight, "iv_multiplier": iv_multiplier, "pnl": _out(pnl),
                         "return_pct": _out(pnl / entry * 100),
                         "pnl_change_from_iv_assumption": _out(quantity * (proceeds - baseline_proceeds))
                         if strategy != "shares" else None})
        weights.append(weight)
        moves.append(move)
    total_weight, tolerance = sum(weights), 1e-8
    if abs(total_weight - 1) > tolerance:
        raise _CandidateRuleError("scenario_weights_sum", "scenario", "Scenario weights must sum to one.",
                                  {"total_weight": total_weight}, {"required_total_weight": 1, "tolerance": tolerance})
    if min(moves) >= 0 or max(moves) <= 0:
        _block(result, "missing_scenario_move_direction", "scenario", "Include both negative and positive underlying moves.",
               {"min_move_pct": min(moves), "max_move_pct": max(moves)},
               {"negative_move_pct_below": 0, "positive_move_pct_above": 0})
    expected = sum(weight * pnl for weight, pnl in zip(weights, raw_pnl))
    std = sqrt(sum(weight * (pnl - expected) ** 2 for weight, pnl in zip(weights, raw_pnl)))
    result.update({
        "scenario_source": source.strip(), "scenarios": outcomes, "scenario_expected_pnl": _out(expected),
        "scenario_expected_return_pct": _out(expected / entry * 100), "scenario_pnl_std": _out(std),
        "scenario_pnl_range": {"worst": _out(min(raw_pnl)), "best": _out(max(raw_pnl))},
        "scenario_probability_of_profit": _out(sum(weight for weight, pnl in zip(weights, raw_pnl) if pnl > 0)),
        "scenario_return_to_risk": _out(expected / std) if std else None,
        "note": "Scenario weights are assumptions. European option model values are sensitivities; spreads, liquidity and execution can differ. Paper performance is evidence, not proof of reliability.",
    })
    if expected <= 0:
        _block(result, "nonpositive_expected_return", "scenario", "Estimated scenario return after modeled costs is not positive.",
               {"expected_pnl_usd": expected, "expected_return_pct": expected / entry * 100},
               {"expected_pnl_usd_above": 0})
    if std == 0:
        _block(result, "insensitive_scenarios", "scenario", "Scenario outcomes do not show sensitivity to the assumed moves.",
               {"pnl_std_usd": std}, {"pnl_std_usd_above": 0})
    if not result["reasons"]:
        result.update({"status": "paper_candidate", "can_paper_trade": True})
    return result
