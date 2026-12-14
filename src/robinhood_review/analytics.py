"""Read-only portfolio calculations for the official Robinhood MCP."""

from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

Payload = Mapping[str, Any]
EASTERN = ZoneInfo("America/New_York")


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _number(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _rounded(value: Decimal | None) -> str | None:
    if value is None:
        return None
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(abs(rounded) if not rounded else rounded, "f")


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _close_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _market_price(
    result: Payload,
    price_basis: str,
) -> tuple[Decimal | None, str | None]:
    quote = result.get("quote") or {}
    if quote.get("has_traded") is False or quote.get("state", "active") != "active":
        return None, None

    if price_basis == "close":
        close = result.get("close") or {}
        price = _decimal(close.get("price"))
        stamp = _close_date(close.get("date"))
        return (price, stamp) if price and price > 0 and stamp else (None, None)

    trades = []
    for price_field, time_field in (
        ("last_trade_price", "venue_last_trade_time"),
        ("last_non_reg_trade_price", "venue_last_non_reg_trade_time"),
    ):
        price = _decimal(quote.get(price_field))
        raw_time = quote.get(time_field)
        stamp = _timestamp(raw_time)
        if price and price > 0 and stamp:
            trades.append((stamp, price, raw_time))
    if not trades:
        return None, None
    _, price, raw_time = max(trades, key=lambda trade: trade[0])
    return price, raw_time


def _quote_change(quote: Payload, price: Decimal | None, raw_time: str | None) -> tuple[Decimal | None, Decimal | None]:
    previous_close = _decimal(quote.get("adjusted_previous_close"))
    previous_close_date = _close_date(quote.get("previous_close_date"))
    last_trade_at = _timestamp(raw_time)
    if price is None or last_trade_at is None or previous_close_date is None or previous_close is None or previous_close <= 0:
        return None, None
    # Robinhood can roll its prior-close field forward while the last regular print remains frozen.
    session_time = last_trade_at.astimezone(EASTERN)
    trade_date = session_time.date().isoformat()
    if trade_date < previous_close_date or (trade_date == previous_close_date and session_time.hour < 16):
        return None, None
    change = price - previous_close
    return change, change / previous_close * 100


def portfolio_snapshot(
    positions: Iterable[Payload | None] | None,
    quotes: Iterable[Payload | None] | None,
    portfolio: Payload,
    *,
    price_basis: str = "close",
) -> dict[str, Any]:
    """Calculate open equity P&L from the Robinhood MCP ``data`` fields.

    Pass the complete ``get_equity_positions`` positions list (all pages), the
    merged ``get_equity_quotes`` results list, and the ``get_portfolio`` data
    object. ``close`` uses official closes from the most recent date found among
    the positions. ``latest_trade`` uses the most recent reported trade for each
    symbol and preserves its timestamp; it does not imply a live or fresh price.
    Figures are returned as strings. A weight is signed quote value divided by
    the broker's account value, which can have a different valuation timestamp.
    """
    if price_basis not in {"close", "latest_trade"}:
        raise ValueError("price_basis must be 'close' or 'latest_trade'")

    quotes_by_symbol = {}
    for result in quotes or ():
        if result is not None:
            quote = result.get("quote") or {}
            close = result.get("close") or {}
            symbol = quote.get("symbol") or close.get("symbol")
            if symbol:
                quotes_by_symbol[symbol] = result

    open_positions = []
    for position in positions or ():
        if position is None:
            continue
        quantity = _decimal(position.get("quantity"))
        symbol = position.get("symbol")
        if quantity is None or not symbol:
            raise ValueError("Every position must have a symbol and valid quantity")
        if quantity != 0 or position.get("type") == "boxed":
            open_positions.append((position, quantity))

    prices = {
        position["symbol"]: _market_price(
            quotes_by_symbol.get(position["symbol"], {}), price_basis
        )
        for position, _ in open_positions
    }
    close_date = None
    if price_basis == "close":
        close_date = max((stamp for _, stamp in prices.values() if stamp), default=None)

    total_value = _decimal(portfolio.get("total_value"))
    known_value = Decimal(0)
    known_pnl = Decimal(0)
    rows = []
    unpriced_symbols = set()
    unknown_pnl_symbols = set()
    for position, quantity in open_positions:
        symbol = position["symbol"]
        result = quotes_by_symbol.get(symbol, {})
        quote = result.get("quote") or {}
        price, stamp = prices[symbol]
        if (price_basis == "close" and stamp != close_date) or position.get("type") == "boxed":
            price, stamp = None, None
        last_price, last_price_at = _market_price(result, "latest_trade")
        change, change_pct = _quote_change(quote, last_price, last_price_at)
        day_pnl = None
        if change is not None and _decimal(position.get("intraday_quantity")) == 0 and position.get("type") != "boxed":
            day_pnl = change * quantity
        value = quantity * price if price is not None else None
        avg_cost = _decimal(position.get("average_buy_price"))
        if (avg_cost is not None and avg_cost < 0) or position.get("type") == "boxed":
            avg_cost = None
        cost_basis = abs(quantity) * avg_cost if avg_cost is not None else None
        pnl = quantity * (price - avg_cost) if price is not None and avg_cost is not None else None
        if value is None:
            unpriced_symbols.add(symbol)
        else:
            known_value += value
        if pnl is None:
            unknown_pnl_symbols.add(symbol)
        else:
            known_pnl += pnl
        rows.append({
            "symbol": symbol,
            "type": position.get("type") or ("short" if quantity < 0 else "long"),
            "quantity": _number(quantity),
            "average_cost_per_share": _number(avg_cost),
            "cost_basis": _rounded(cost_basis),
            "price": _number(price),
            "price_as_of": stamp,
            "last_price": _number(last_price),
            "last_price_at": last_price_at,
            "last_price_change_pct": _rounded(change_pct),
            "day_pnl_estimate": _rounded(day_pnl),
            "market_value": _rounded(value),
            "estimated_account_weight_pct": _rounded(value / total_value * 100)
            if value is not None and total_value is not None and total_value > 0 else None,
            "unrealized_pnl": _rounded(pnl),
            "unrealized_pnl_pct": _rounded(pnl / cost_basis * 100)
            if pnl is not None and cost_basis else None,
        })

    rows.sort(key=lambda row: (
        -abs(Decimal(row["market_value"] or "0")), row["symbol"]
    ))
    known_rows = [row for row in rows if row["unrealized_pnl"] is not None]
    gainers = sorted(known_rows, key=lambda row: -Decimal(row["unrealized_pnl"]))
    losers = sorted(known_rows, key=lambda row: Decimal(row["unrealized_pnl"]))
    buying_power = portfolio.get("buying_power") or {}
    return {
        "currency": portfolio.get("currency"),
        "account_value": _rounded(total_value),
        "cash": _rounded(_decimal(portfolio.get("cash"))),
        "buying_power": _rounded(_decimal(buying_power.get("buying_power"))),
        "broker_asset_values": {
            name.removesuffix("_value"): _rounded(_decimal(portfolio[name]))
            for name in (
                "equity_value", "options_value", "crypto_value", "futures_value",
                "event_contracts_value", "fixed_income_value", "mutual_funds_value",
            )
            if name in portfolio
        },
        "equities": {
            "price_basis": price_basis,
            "close_date": close_date,
            "positions": rows,
            "unpriced_symbols": sorted(unpriced_symbols),
            "unknown_pnl_symbols": sorted(unknown_pnl_symbols),
            "market_value": None if unpriced_symbols else _rounded(known_value),
            "unrealized_pnl": None if unknown_pnl_symbols else _rounded(known_pnl),
            "priced_market_value_subtotal": _rounded(known_value),
            "known_pnl_subtotal": _rounded(known_pnl),
            "top_gainers": [row for row in gainers if Decimal(row["unrealized_pnl"]) > 0][:5],
            "top_losers": [row for row in losers if Decimal(row["unrealized_pnl"]) < 0][:5],
        },
    }


def realized_summary(breakdown: Mapping[str, Payload | None]) -> dict[str, Any]:
    """Summarize ``get_realized_pnl`` data objects for the same time window.

    Supply ``all`` for the unfiltered broker total, and optional class keys such
    as ``equity``, ``option``, and ``crypto``. Use ``None`` for a failed class
    request. Never expose the echoed account number or infer missing totals.
    """
    result = {}
    for asset_class, data in breakdown.items():
        if data is None:
            result[asset_class] = None
            continue
        periods = []
        for period in data.get("data_points") or ():
            count = period.get("number_of_trades")
            if not count:
                continue
            periods.append({
                "start_time": period.get("start_time"),
                "end_time": period.get("end_time"),
                "closing_trades": count,
                "realized_pnl": _rounded(_decimal(period.get("realized_gain"))),
            })
        losing_periods = [
            period for period in periods
            if period["realized_pnl"] is not None and Decimal(period["realized_pnl"]) < 0
        ]
        result[asset_class] = {
            "window": data.get("window"),
            "currency": data.get("display_currency"),
            "realized_pnl": _rounded(_decimal(data.get("total_returns"))),
            "closing_trades": sum(period["closing_trades"] for period in periods),
            "closing_trades_with_unknown_pnl": sum(
                period["closing_trades"] for period in periods if period["realized_pnl"] is None
            ),
            "latest_active_period": periods[-1] if periods else None,
            "largest_loss_period": min(
                losing_periods, key=lambda period: Decimal(period["realized_pnl"]), default=None
            ),
        }
    return result
