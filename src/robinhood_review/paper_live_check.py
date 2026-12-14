"""Exercise guarded entries using observed prices in a separate diagnostic ledger."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import sleep

from .market_sessions import in_regular_session
from .paper_mcp import GuardedBook, require_plain_path
from .paper_policy import OPTION_FEE, choose_option
from .practice import enter, fresh_quote, midpoint, quote_time


SYMBOL = "IWM"  # Public, one-time execution fixture. This is not an ongoing watch target.


def live_entry_check(queue, job, directory, client):
    now = datetime.now(timezone.utc)
    if not in_regular_session(now):
        raise ValueError("Live entry verification requires regular market hours.")
    root = directory / "paper-entry-verification" / job["id"]
    path = root / "fixture.sqlite3"
    for suffix in ("", "-wal", "-shm", "-journal"):
        require_plain_path(path.with_name(path.name + suffix))
    book = GuardedBook(path, lambda: queue.check(job))
    if not path.is_file():
        book.configure("30000")
    underlying = {"kind": "stock", "symbol": SYMBOL}
    spot = fresh_quote(client, underlying, depth=True)
    stock_result = _exercise(book, underlying, spot, client)
    if not stock_result.get("fill_id") or not stock_result.get("close_id"):
        raise ValueError("Live stock quotes were received, but the guarded fill and close did not both complete.")

    planned = datetime.now(timezone.utc) + timedelta(days=2)
    prior_option = book.find_prediction("diagnostic:option")
    instrument = prior_option["instrument"] if prior_option else choose_option(client, SYMBOL, "call", Decimal(midpoint(spot)), planned)
    quote = fresh_quote(client, instrument, depth=True)
    midpoint(quote)
    if (Decimal(str(quote.get("bid_size") or 0)) < 1 or Decimal(str(quote.get("ask_size") or 0)) < 1
            or Decimal(str(quote.get("implied_volatility") or 0)) <= 0):
        raise ValueError("Live option quote lacked displayed size or positive implied volatility.")
    result = _exercise(book, instrument, quote, client)
    if not result.get("fill_id") or not result.get("close_id"):
        reason = " ".join(result.get("reasons", []))
        raise ValueError(f"Live option quote arrived, but the guarded fill and close did not both complete. {reason}".strip())
    return {"persisted": True, "stock": stock_result, "option": result,
            "basis": "Separate test ledger. Live prices and displayed sizes with synthetic decision inputs."}


def _exercise(book, instrument, entry_quote, client):
    option = instrument["kind"] == "option"
    key = "diagnostic:option" if option else "diagnostic:stock"
    strategy = "call" if option else "shares"
    now = datetime.now(timezone.utc)
    observed = {"entry_quote_as_of": entry_quote["as_of"], "source": entry_quote["source"], "strategy": strategy}
    prediction = book.find_prediction(key) or book.predict({
        "symbol": SYMBOL, "instrument": instrument, "strategy": f"Isolated live-price {strategy} test", "direction": "up",
        "horizon_days": 1, "exit_after": (now + timedelta(minutes=12)).isoformat(), "max_loss_usd": "500",
        "thesis": "Synthetic test signal. This is not a research thesis.",
        "exit_plan": "Capture a later fresh quote after entry to test selling and accounting.",
        "opportunity_key": key, "evidence": {"diagnostic": True, "as_of": entry_quote["as_of"]},
    })
    fixture = {"last_bar_at": (now - timedelta(days=1)).isoformat(),
               "signals": {"rsi_vs_50": "bullish", "close_vs_sma20": "bullish"}}
    stress = [{"move_pct": -7, "weight": .30, "iv_multiplier": .65},
              {"move_pct": 7, "weight": .70, "iv_multiplier": .65}]
    terms = {"quantity": 1, "fee_per_unit": str(OPTION_FEE if option else 0), "slippage_bps": 5,
             "max_loss": 500, "max_concentration_pct": 2, "scenario_source": "Synthetic test assumptions",
             "scenarios": stress}
    observed.update(option_iv_present=bool(entry_quote.get("implied_volatility")) if option else None,
                    bid=entry_quote["bid"], ask=entry_quote["ask"], bid_size=entry_quote.get("bid_size"),
                    ask_size=entry_quote.get("ask_size"))
    result = enter(book, {"prediction_id": prediction["id"], "candidate": terms},
                   mcp_factory=lambda: nullcontext(client), idempotent=True,
                   analysis={"technicals": fixture}, require_benchmark=True, require_sellout=True)
    fill = result["fill"]
    if not fill:
        return {**observed, "status": result["validation"]["status"], "reasons": result["validation"].get("reasons", [])}
    saved = book.get_position(fill["id"])
    if saved.get("exit_execution"):
        return {**observed, "status": "closed", "fill_id": fill["id"], "close_id": saved["exit_execution"]["id"]}
    closes = None
    for _ in range(5):
        sleep(1)
        quote = fresh_quote(client, prediction["instrument"], depth=True)
        if quote_time(quote) > quote_time(fill["quote"]) and Decimal(quote["bid"]) > 0:
            closes = book.close(fill["id"], quote, reason="diagnostic", fee=terms["fee_per_unit"], slippage_bps=5)
            break
    return {**observed, "status": "closed" if closes else "awaiting_later_quote",
            "fill_id": fill["id"], "close_id": closes["id"] if closes else None}
