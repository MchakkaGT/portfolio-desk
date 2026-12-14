"""Translate a prospective strategy allocation into affordable, executable paper units."""

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN


VERSION = "strategy-cash-allocation-v1"
CONCENTRATION_WARNING_PCT = 2


class SizingError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def allocation_pct(plan):
    if not isinstance(plan, dict) or not all(
        isinstance(plan.get(key), str) and plan[key].strip() for key in ("rationale", "downside")
    ):
        raise SizingError("missing_allocation_plan", "The proposed size needs a thesis-based rationale and downside assessment.")
    try:
        fraction = Decimal(str(plan.get("cash_pct")))
    except InvalidOperation:
        fraction = None
    if fraction is None or not fraction.is_finite() or not 0 < fraction <= 100:
        raise SizingError("invalid_cash_fraction", "Propose a positive percentage of available paper cash up to 100%.")
    return fraction


def size_entry(plan, buying_power, quote, *, multiplier=1, fee=Decimal(0), slippage_bps):
    pct = allocation_pct(plan)
    cash = Decimal(str(buying_power))
    if not cash.is_finite() or cash < 0:
        raise ValueError("Current virtual buying power is unavailable.")
    budget = (cash * pct / 100).quantize(Decimal(".01"), rounding=ROUND_DOWN)
    ask, bid_size, ask_size = (Decimal(str(quote[key])) for key in ("ask", "bid_size", "ask_size"))
    if not all(x.is_finite() and x > 0 for x in (ask, bid_size, ask_size)):
        raise ValueError("A positive executable ask and two-sided displayed sizes are required.")
    price = (ask * (1 + slippage_bps / 10000)).quantize(Decimal(".000001"), rounding=ROUND_CEILING)
    unit_loss = price * multiplier + 2 * fee
    quantity = int(min(budget // unit_loss, bid_size, ask_size))
    if quantity < 1:
        raise SizingError("no_affordable_executable_unit", "The proposed cash allocation or displayed depth cannot cover one whole unit including costs.")
    return {"version": VERSION, "cash_pct": str(pct), "rationale": plan["rationale"].strip(),
            "downside": plan["downside"].strip(), "available_cash": str(cash), "budget_usd": str(budget),
            "quantity": quantity, "ask": str(ask), "bid_size": str(bid_size), "ask_size": str(ask_size),
            "quote_as_of": quote["as_of"], "maximum_loss_per_unit": str(unit_loss)}
