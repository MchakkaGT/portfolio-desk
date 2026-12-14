"""Versioned paper research guidance and descriptive quote-cost arithmetic."""

from decimal import Decimal, InvalidOperation

from .market import EXTENDED_SLIPPAGE_BPS
from .paper_policy import SLIPPAGE_BPS


VERSION = "paper-judgment-v1"
BASELINE = "market-and-earnings-v3@3bdf446"
DECISIVE_FACTORS = ("supported_setup", "negative_net_edge", "adverse_thesis", "downside_risk",
                    "insufficient_evidence", "missing_input", "execution_unavailable", "capacity")
GUIDANCE = (
    "This is a virtual-capital experiment. Evaluate justified risk without requiring certainty. "
    "Conflicting evidence, a wide return interval, or an unproven historical edge can warrant a smaller position "
    "or a pass depending on the thesis; none alone mandates a pass. Sparse exact-regime comparisons are unknown "
    "statistical evidence, not a negative expected-return estimate or an execution prohibition. A positive lower "
    "confidence bound and an outcome interval entirely above zero are not entry requirements. "
    "For each assessment compare an appropriately smaller position, the proposed position, and cash. "
    "Use supplied decision_costs for the stock's displayed spread and slippage. Distinguish a gross price forecast "
    "from its approximate net share return, event gaps and downside risk. "
    "For earnings use investment_evidence.options for the actual sampled contracts, premiums, sizes, "
    "fees and pricing limitations. An unavailable option does not make an eligible share setup unavailable. "
    "Earlier valid company and independent research can support a technical swing without a new headline. "
    "Describe the specific decisive factor in trade_assessment, the downside and how sizing/exit rules address it, "
    "and the observable condition that would change a pass. Do not require a win-rate threshold or pretend that "
    "subjective probabilities are calibrated. A negative net expected return, unsupported thesis, unavailable "
    "execution data or unacceptable downside is a valid reason to pass. "
    "Every proposal still goes through independent deterministic execution and risk validation. "
)


def quote_costs(reference):
    """Describe a whole share at the displayed touch; this does not authorize a fill."""
    try:
        bid, ask = (Decimal(str(reference[key])) for key in ("bid", "ask"))
        stamp = reference["as_of"]
        if not all(p.is_finite() for p in (bid, ask)) or not 0 < bid <= ask or not isinstance(stamp, str) or not stamp:
            raise ValueError
    except (InvalidOperation, ValueError, TypeError, KeyError):
        return {"status": "unavailable", "reason": "two_sided_reference_missing"}
    session = reference.get("session", "regular")
    slippage = EXTENDED_SLIPPAGE_BPS if session != "regular" else SLIPPAGE_BPS
    entry = ask * (1 + slippage / 10000)
    flat_proceeds = bid * (1 - slippage / 10000)
    return {"status": "descriptive", "version": VERSION, "as_of": stamp,
            "bid": str(bid), "ask": str(ask), "session": session,
            "slippage_bps_per_side": str(slippage),
            "share_round_trip_cost_pct": str((1 - flat_proceeds / entry) * 100),
            "share_entry_price_after_slippage": str(entry),
            "limitations": "Constant displayed spread and assumed slippage; future depth, gaps and spreads are unknown. "
                            "Option returns require the specific premium, time and volatility assumptions."}


def decision_economics(choice, reference):
    costs = quote_costs(reference)
    result = {"version": VERSION, "quote_costs": costs, "authorizes_entry": False}
    if costs["status"] == "unavailable":
        return result
    try:
        expected = Decimal(str(choice.get("expected_underlying_pct")))
        if not expected.is_finite() or expected <= -100:
            raise ValueError
    except (InvalidOperation, TypeError, ValueError):
        return {**result, "forecast_status": "unavailable"}
    bid, ask = Decimal(costs["bid"]), Decimal(costs["ask"])
    midpoint = (bid + ask) / 2
    projected_bid = max(Decimal(0), midpoint * (1 + expected / 100) - (ask - bid) / 2)
    slip = Decimal(costs["slippage_bps_per_side"]) / 10000
    net = (projected_bid * (1 - slip) / Decimal(costs["share_entry_price_after_slippage"]) - 1) * 100
    result.update(underlying_forecast_pct=str(expected), indicative_net_share_return_pct=str(net),
                  pass_with_positive_net_share_forecast=choice.get("strategy") == "pass" and net > 0,
                  interpretation="A positive forecast after approximate share costs is a review flag. "
                                 "It does not establish favorable tail risk, source quality or validated expected P&L.")
    return result
