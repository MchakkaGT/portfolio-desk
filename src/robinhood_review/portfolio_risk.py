"""Descriptive paper-portfolio risk from matched, completed daily observations."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from math import ceil, isfinite, sqrt
from statistics import mean

from .market_sessions import EASTERN, regular_close


VERSION = "portfolio-risk-v1"
MIN_SAMPLES = 40
MIN_CVAR_SAMPLES = 60
MAX_RETURNS = 126
SHRINKAGE = .20


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if isfinite(value) else None


def _instant(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Portfolio analysis requires a timezone-aware as_of.")
    return stamp.astimezone(timezone.utc)


def _warning(code, message, **details):
    return {"code": code, "message": message, **details}


def _completed_prices(rows, as_of):
    prices, conflicts = {}, set()
    for row in rows or ():
        if not isinstance(row, dict) or row.get("interpolated"):
            continue
        try:
            raw_date = row.get("date") or (row.get("timestamp") or "")[:10]
            day = date.fromisoformat(raw_date)
            close = regular_close(day)
            available = datetime.combine(day, close, EASTERN) if close else None
        except (ValueError, TypeError):
            continue
        price = _number(row.get("close", row.get("close_price")))
        if available is None or available > as_of or price is None or price <= 0:
            continue
        if day in prices and prices[day] != price:
            conflicts.add(day)
        prices[day] = price
    return {day: value for day, value in prices.items() if day not in conflicts}


def _previous_session(day):
    for offset in range(1, 11):
        previous = day - timedelta(days=offset)
        if regular_close(previous):
            return previous
    return None


def _returns(prices):
    return {day: price / prices[previous] - 1 for day, price in prices.items()
            if (previous := _previous_session(day)) in prices}


def _last_completed(as_of):
    local = as_of.astimezone(EASTERN)
    for offset in range(11):
        day = local.date() - timedelta(days=offset)
        close = regular_close(day)
        if close and datetime.combine(day, close, EASTERN) <= as_of:
            return day
    return None


def _positions(positions):
    totals, options, proxies = defaultdict(float), set(), set()
    for position in positions:
        instrument = position.get("instrument") or {}
        symbol = instrument.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        market = _number(position.get("market_value"))
        cost = _number(position.get("entry_cost"))
        if market is None:
            if cost is None or cost < 0:
                totals[symbol] = None
                continue
            market = cost
            proxies.add(symbol)
        if market < 0 or totals.get(symbol) is None and symbol in totals:
            totals[symbol] = None
            continue
        totals[symbol] += market
        if instrument.get("kind") == "option":
            options.add(symbol)
    return dict(totals), options, proxies


def _covariance(left, right):
    left_mean, right_mean = mean(left), mean(right)
    return sum((x - left_mean) * (y - right_mean) for x, y in zip(left, right)) / (len(left) - 1)


def _correlations(candidate, values, returns, latest):
    rows = []
    for symbol in sorted(values):
        if symbol == candidate:
            continue
        common = sorted(returns.get(candidate, {}).keys() & returns.get(symbol, {}).keys())[-MAX_RETURNS:]
        left = [returns[candidate][day] for day in common]
        right = [returns[symbol][day] for day in common]
        raw, shrunk = None, None
        fresh = bool(common and common[-1] == latest)
        if len(common) >= MIN_SAMPLES and fresh:
            spread = _covariance(left, left) * _covariance(right, right)
            if spread > 0:
                raw = max(-1.0, min(1.0, _covariance(left, right) / sqrt(spread)))
                shrunk = raw * (1 - SHRINKAGE)
        candidate_down = sum(move < 0 for move in left)
        both_down = sum(a < 0 and b < 0 for a, b in zip(left, right))
        rows.append({"symbol": symbol, "samples": len(common),
                     "start": common[0].isoformat() if common else None,
                     "end": common[-1].isoformat() if common else None,
                     "fresh": fresh, "raw_correlation": round(raw, 6) if raw is not None else None,
                     "shrunk_correlation": round(shrunk, 6) if shrunk is not None else None,
                     "joint_down_days": both_down, "candidate_down_days": candidate_down,
                     "downside_cooccurrence_fraction": round(both_down / candidate_down, 6)
                     if candidate_down and len(common) >= MIN_SAMPLES and fresh else None})
    return rows


def _risk(panel, weights, *, known=True):
    sample = len(panel)
    empty = {"daily_volatility_pct": None, "historical_cvar_95_loss_pct": None,
             "samples": sample, "cvar_tail_samples": 0,
             "start": next(iter(panel)).isoformat() if panel else None,
             "end": next(reversed(panel)).isoformat() if panel else None}
    if not known or sample < MIN_SAMPLES:
        return empty
    if not weights:
        return {**empty, "daily_volatility_pct": 0.0,
                "historical_cvar_95_loss_pct": 0.0 if sample >= MIN_CVAR_SAMPLES else None,
                "cvar_tail_samples": ceil(sample * .05) if sample >= MIN_CVAR_SAMPLES else 0}
    symbols = list(weights)
    columns = {symbol: [row[symbol] for row in panel.values()] for symbol in symbols}
    variance = 0.0
    for left in symbols:
        for right in symbols:
            covariance = _covariance(columns[left], columns[right])
            if left != right:
                covariance *= 1 - SHRINKAGE
            variance += weights[left] * weights[right] * covariance
    result = {**empty, "daily_volatility_pct": round(sqrt(max(0, variance)) * 100, 6)}
    if sample >= MIN_CVAR_SAMPLES:
        portfolio = sorted(sum(weights[symbol] * row[symbol] for symbol in symbols) for row in panel.values())
        count = ceil(sample * .05)
        result.update(historical_cvar_95_loss_pct=round(max(0, -mean(portfolio[:count])) * 100, 6),
                      cvar_tail_samples=count)
    return result


def portfolio_context(histories, positions, *, equity, candidate, candidate_sector=None, sectors=None,
                      candidate_debit="500", candidate_kind="stock", as_of):
    """Describe a candidate's incremental risk. Findings do not authorize or block fills."""
    stamp = _instant(as_of)
    capital, debit = _number(equity), _number(candidate_debit)
    if not isinstance(candidate, str) or not candidate or debit is None or debit <= 0:
        raise ValueError("Portfolio context needs a ticker and positive hypothetical debit.")
    if candidate_kind not in {"stock", "option"}:
        raise ValueError("Candidate kind must be stock or option.")
    values, options, proxies = _positions(positions)
    warnings = []
    if capital is None or capital <= 0:
        warnings.append(_warning("portfolio_equity_unknown", "Current virtual equity is unavailable."))
        capital = None
    missing_exposure = sorted(symbol for symbol, value in values.items() if value is None)
    if missing_exposure:
        warnings.append(_warning("exposure_unknown", "Some virtual positions have no usable value.",
                                 symbols=missing_exposure))
    if proxies:
        warnings.append(_warning("entry_cost_proxy", "Entry cost substitutes for unavailable current position marks.",
                                 symbols=sorted(proxies)))
    if options:
        warnings.append(_warning("option_delta_unmodeled", "Option exposure is premium only. Delta and nonlinear risk are unknown.",
                                 symbols=sorted(options)))
    if candidate_kind == "option":
        warnings.append(_warning("candidate_option_delta_unmodeled",
                                 "Candidate option premium is known, but its delta and nonlinear return risk are unknown."))
    symbols = set(values) | {candidate}
    returns = {symbol: _returns(_completed_prices(histories.get(symbol, []), stamp)) for symbol in symbols}
    latest = _last_completed(stamp)
    stale = sorted(symbol for symbol in symbols if not returns[symbol] or max(returns[symbol]) != latest)
    if stale:
        warnings.append(_warning("risk_history_unavailable", "Current matched daily-return history is missing or stale.",
                                 symbols=stale, required_through=latest.isoformat() if latest else None))
    common = sorted(set.intersection(*(set(returns[symbol]) for symbol in symbols)))[-MAX_RETURNS:]
    panel = {day: {symbol: returns[symbol][day] for symbol in symbols} for day in common}
    if len(common) < MIN_SAMPLES:
        warnings.append(_warning("insufficient_risk_samples", "At least 40 matched daily returns are needed for covariance.",
                                 observed=len(common), threshold=MIN_SAMPLES))
    elif len(common) < MIN_CVAR_SAMPLES:
        warnings.append(_warning("insufficient_tail_samples", "At least 60 matched daily returns are needed for historical tail loss.",
                                 observed=len(common), threshold=MIN_CVAR_SAMPLES))
    known = bool(capital and capital > 0 and not missing_exposure and not options and not stale)
    weights = {symbol: value / capital for symbol, value in values.items() if value is not None} if capital and capital > 0 else {}
    after_weights = dict(weights)
    if capital and capital > 0:
        after_weights[candidate] = after_weights.get(candidate, 0) + debit / capital
    sectors = sectors or {}
    sector_values = defaultdict(float)
    for symbol, value in values.items():
        if value is not None:
            sector_values[sectors.get(symbol) or "unknown"] += value
    sector_name = candidate_sector or sectors.get(candidate) or "unknown"
    after_sectors = dict(sector_values)
    after_sectors[sector_name] = after_sectors.get(sector_name, 0) + debit
    exposure = {"basis": "entry_cost_proxy" if proxies else "current_mark",
                "position_values": values, "option_premium_symbols": sorted(options),
                "before_sector_values": dict(sector_values), "after_sector_values": after_sectors,
                "candidate_sector": sector_name, "equity": capital, "hypothetical_debit": debit,
                "before_sector_weights_pct": {sector: round(value / capital * 100, 6)
                                               for sector, value in sector_values.items()} if capital else {},
                "after_sector_weights_pct": {sector: round(value / capital * 100, 6)
                                              for sector, value in after_sectors.items()} if capital else {},
                "invested_before_pct": round(sum(weights.values()) * 100, 6) if capital and not missing_exposure else None,
                "invested_after_pct": round(sum(after_weights.values()) * 100, 6) if capital and not missing_exposure else None,
                "candidate_symbol_after_pct": round(after_weights.get(candidate, 0) * 100, 6) if capital else None}
    before = _risk(panel, weights, known=known)
    after = _risk(panel, after_weights, known=known and candidate_kind == "stock")
    marginal = (after["daily_volatility_pct"] - before["daily_volatility_pct"]
                if after["daily_volatility_pct"] is not None and before["daily_volatility_pct"] is not None else None)
    correlations = _correlations(candidate, values, returns, latest)
    for row in correlations:
        if row["raw_correlation"] is not None and row["raw_correlation"] >= .8:
            warnings.append(_warning("high_candidate_correlation", "Candidate and existing virtual exposure have high observed correlation.",
                                     symbol=row["symbol"], observed=row["raw_correlation"], threshold=.8,
                                     samples=row["samples"]))
    return {"version": VERSION, "mode": "shadow", "as_of": stamp.isoformat(), "candidate": candidate,
            "candidate_kind": candidate_kind,
            "method": {"max_daily_returns": MAX_RETURNS, "covariance_shrinkage": SHRINKAGE,
                       "minimum_covariance_samples": MIN_SAMPLES, "minimum_cvar_samples": MIN_CVAR_SAMPLES,
                       "cash_daily_market_return": 0, "return_basis": "matched completed split-adjusted daily closes",
                       "cvar_method": "mean of worst ceil(5% * samples) daily portfolio returns"},
            "exposure": exposure, "correlations": correlations, "before": before, "after": after,
            "marginal_daily_volatility_pp": round(marginal, 6) if marginal is not None else None,
            "warnings": warnings}


def validate_context(context, live_positions, equity, debit):
    """Refresh shadow consistency findings without adding a new trading gate."""
    warnings = list(context.get("warnings") or [])
    values, _, _ = _positions(live_positions)
    exposure = context.get("exposure") or {}
    if values != exposure.get("position_values") or _number(equity) != exposure.get("equity"):
        warnings.append(_warning("portfolio_context_changed", "Virtual exposures changed after this descriptive analysis."))
    if _number(debit) != exposure.get("hypothetical_debit"):
        warnings.append(_warning("hypothetical_debit_changed", "Actual sizing differs from the descriptive hypothetical allocation."))
    return {"version": VERSION, "mode": "shadow", "would_block": False, "reasons": [], "warnings": warnings}
