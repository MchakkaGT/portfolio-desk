"""Dated financial growth and quality metrics from the official read-only feed."""

from datetime import date, datetime, timedelta, timezone
from math import isfinite


def number(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def _ratio(numerator, denominator, scale=100):
    return numerator / denominator * scale if numerator is not None and denominator is not None and denominator > 0 else None


def _growth(current, prior):
    return _ratio(current - prior, prior) if current is not None and prior is not None else None


def _quarter(row):
    year, quarter = row.get("fiscal_year"), row.get("fiscal_quarter")
    return year * 4 + quarter if type(year) is int and type(quarter) is int and 1 <= quarter <= 4 else None


def _metric(row, key):
    return number(row.get(key))


def financial_context(financials, fundamentals, ratings, *, as_of):
    """Current reported values are never presented as a historical point-in-time feed."""
    now = as_of if isinstance(as_of, datetime) else datetime.fromisoformat(as_of)
    if now.utcoffset() is None:
        raise ValueError("Financial evidence requires a timezone-aware observation time.")
    today = now.astimezone(timezone.utc).date()
    periods = {}
    for raw in financials or []:
        if not isinstance(raw, dict) or (quarter := _quarter(raw)) is None:
            continue
        try:
            end = date.fromisoformat(raw["period_end_date"])
        except (TypeError, ValueError, KeyError):
            continue
        if end > today or quarter in periods:
            continue
        periods[quarter] = {**raw, "period_end_date": end.isoformat()}
    ordered = sorted(periods, reverse=True)
    result = {"version": "financial-context-v1", "observed_at": now.isoformat(),
              "source": "Robinhood reported quarterly financials and equity fundamentals",
              "historical_backtest_eligible": False,
              "availability": "Quarter publication timestamps and restatement vintages are absent.",
              "reported_periods": len(periods), "latest_period_end": None,
              "revenue_yoy_pct": None, "net_income_yoy_pct": None, "gross_margin_pct": None,
              "gross_margin_yoy_change_pp": None, "net_margin_pct": None, "net_margin_yoy_change_pp": None,
              "ttm_revenue": None, "ttm_net_income": None, "price_to_sales": None, "ttm_earnings_yield_pct": None,
              "flags": [], "analyst_context": None}
    cap = number((fundamentals or {}).get("market_cap_usd"))
    if ordered:
        latest = periods[ordered[0]]
        prior = periods.get(ordered[0] - 4, {})
        revenue, net, gross = (_metric(latest, key) for key in ("revenue", "net_income", "gross_profit"))
        prior_revenue, prior_net, prior_gross = (_metric(prior, key) for key in ("revenue", "net_income", "gross_profit"))
        margin, prior_margin = _ratio(net, revenue), _ratio(prior_net, prior_revenue)
        gross_margin, prior_gross_margin = _ratio(gross, revenue), _ratio(prior_gross, prior_revenue)
        result.update(latest_period_end=latest["period_end_date"], revenue_yoy_pct=_growth(revenue, prior_revenue),
                      net_income_yoy_pct=_growth(net, prior_net), gross_margin_pct=gross_margin, net_margin_pct=margin,
                      gross_margin_yoy_change_pp=gross_margin - prior_gross_margin
                      if gross_margin is not None and prior_gross_margin is not None else None,
                      net_margin_yoy_change_pp=margin - prior_margin
                      if margin is not None and prior_margin is not None else None)
        if revenue is not None and revenue <= 0:
            result["flags"].append("nonpositive_reported_revenue")
        if net is not None and net < 0:
            result["flags"].append("latest_quarter_loss")
        if today - date.fromisoformat(latest["period_end_date"]) > timedelta(days=190):
            result["flags"].append("reported_period_old")
        quarters = [periods.get(ordered[0] - i) for i in range(4)]
        if all(quarters):
            for field in ("revenue", "net_income"):
                values = [_metric(row, field) for row in quarters]
                if all(value is not None for value in values):
                    result["ttm_" + field] = sum(values)
            result["price_to_sales"] = _ratio(cap, result["ttm_revenue"], 1)
            result["ttm_earnings_yield_pct"] = _ratio(result["ttm_net_income"], cap)
        else:
            result["flags"].append("ttm_requires_four_consecutive_quarters")
    else:
        result["flags"].append("reported_financials_unavailable")
    if ratings:
        try:
            raw_stamp = ratings.get("updated_at")
            stamp = datetime.fromisoformat(raw_stamp.replace("Z", "+00:00")) if isinstance(raw_stamp, str) else None
            fresh = stamp is not None and stamp.utcoffset() is not None and timedelta(0) <= now - stamp <= timedelta(days=90)
        except (ValueError, TypeError, KeyError):
            fresh = False
        if fresh:
            result["analyst_context"] = {
                "updated_at": stamp.isoformat(), "buy_count": ratings.get("num_buy_ratings"),
                "hold_count": ratings.get("num_hold_ratings"), "sell_count": ratings.get("num_sell_ratings"),
                "low_target": number(ratings.get("low_price_target")),
                "mean_target": number(ratings.get("mean_price_target")),
                "high_target": number(ratings.get("high_price_target")),
                "horizon": "The feed does not specify the target horizon. These targets do not establish a three-session move."}
        else:
            result["flags"].append("analyst_timestamp_missing_stale_or_future")
    result["unavailable_metrics"] = ["free_cash_flow", "net_debt", "return_on_invested_capital", "publication_vintages"]
    return result
